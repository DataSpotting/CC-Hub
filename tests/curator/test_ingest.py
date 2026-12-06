from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from hub.curator.collectors.base import CollectedArticle
from hub.curator.ingest import normalise_url, plain_text, store_articles, title_hash
from hub.curator.models import Article, Source
from tests.curator.conftest import NOW, make_source


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "HTTPS://News.Example.com/a?utm_source=x&id=1&fbclid=abc#top",
            "https://news.example.com/a?id=1",
        ),
        ("https://example.com", "https://example.com/"),
        ("  http://example.com/x?b=2&a=1  ", "http://example.com/x?b=2&a=1"),
    ],
)
def test_normalise_url_drops_tracking_and_fragment(raw, expected):
    assert normalise_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["javascript:alert(1)", "JavaScript:alert(1)", "ftp://example.com/x", "data:text/html,x",
     "", None, "not a url", "https://", "//example.com/x"],
)
def test_normalise_url_refuses_anything_but_web_pages(raw):
    # These end up in an href; Jinja escaping does nothing about the scheme.
    assert normalise_url(raw) is None


def test_title_hash_ignores_case_punctuation_and_publisher_suffix():
    base = title_hash("Fed holds rates steady", "Reuters")
    assert title_hash("FED HOLDS RATES STEADY!", "Reuters") == base
    assert title_hash("Fed holds rates steady - Reuters", "Reuters") == base
    assert title_hash("Fed holds rates steady — Reuters", "Reuters") == base
    assert title_hash("Fed raises rates", "Reuters") != base


def test_plain_text_strips_html_and_caps_length():
    assert plain_text("<p>Rates <b>held</b> &amp; steady</p>", 100) == "Rates held & steady"
    assert plain_text("x" * 50, 10) == "x" * 10
    assert plain_text(None, 10) is None
    assert plain_text("   ", 10) is None


async def test_store_is_idempotent(session):
    source = await make_source(session)
    items = [
        CollectedArticle(title="One", url="https://example.com/1?utm_campaign=z"),
        CollectedArticle(title="Two", url="https://example.com/2"),
    ]
    first = await store_articles(session, source, items, now=NOW)
    await session.commit()
    second = await store_articles(session, source, items, now=NOW)
    await session.commit()

    assert (first.stored, first.skipped) == (2, 0)
    assert (second.stored, second.skipped) == (0, 2)
    assert await session.scalar(select(func.count(Article.id))) == 2


async def test_same_url_twice_in_one_batch_is_stored_once(session):
    source = await make_source(session)
    items = [
        CollectedArticle(title="One", url="https://example.com/1"),
        CollectedArticle(title="One again", url="https://example.com/1#frag"),
    ]
    result = await store_articles(session, source, items, now=NOW)
    assert (result.stored, result.skipped) == (1, 1)


async def test_cross_source_duplicate_is_linked_not_stored_as_new(session):
    npr = await make_source(session, "NPR")
    newsapi = await make_source(
        session, "NewsAPI: Fed", source_type="newsapi", config={"query": "fed"}
    )
    await store_articles(
        session, npr, [CollectedArticle(title="Fed holds rates", url="https://npr.org/a")],
        now=NOW,
    )
    result = await store_articles(
        session,
        newsapi,
        [CollectedArticle(title="Fed holds rates - NPR", url="https://npr.org/a-amp",
                          publisher="NPR")],
        now=NOW + timedelta(hours=1),
    )
    await session.commit()

    assert (result.stored, result.duplicates) == (0, 1)
    original, copy = (await session.scalars(select(Article).order_by(Article.id))).all()
    assert copy.duplicate_of_id == original.id
    # Credited to the publisher, not the query that found it.
    assert copy.source_id == npr.id


async def test_old_same_title_is_not_a_duplicate(session):
    source = await make_source(session)
    await store_articles(
        session, source, [CollectedArticle(title="Fed holds rates", url="https://x.com/1")],
        now=NOW,
    )
    result = await store_articles(
        session, source, [CollectedArticle(title="Fed holds rates", url="https://x.com/2")],
        now=NOW + timedelta(days=30),
    )
    # A recurring headline next month is a new story.
    assert (result.stored, result.duplicates) == (1, 0)


async def test_newsapi_publisher_becomes_a_publisher_source(session):
    query = await make_source(session, "NewsAPI: Texas", source_type="newsapi",
                              config={"query": "texas"})
    await store_articles(
        session, query,
        [CollectedArticle(title="Austin news", url="https://kut.org/1", publisher="KUT")],
        now=NOW,
    )
    await session.commit()
    kut = await session.scalar(select(Source).where(Source.name == "KUT"))
    assert kut.source_type == "publisher"
    assert kut.credibility == 0.5
    assert not kut.is_fetchable


async def test_store_truncates_and_normalises(session):
    source = await make_source(session)
    published = datetime(2026, 9, 29, 9, 0, tzinfo=UTC).astimezone()
    await store_articles(
        session, source,
        [CollectedArticle(title="T" * 900, url="https://example.com/long",
                          summary="<p>" + "s" * 9000 + "</p>", published_at=published)],
        now=NOW,
    )
    await session.commit()
    article = await session.scalar(select(Article))
    assert len(article.title) == 500
    assert len(article.summary) == 5000
    assert article.published_at == datetime(2026, 9, 29, 9, 0)  # naive UTC


async def test_unusable_items_are_skipped(session):
    source = await make_source(session)
    result = await store_articles(
        session, source,
        [CollectedArticle(title="", url="https://example.com/1"),
         CollectedArticle(title="Script", url="javascript:alert(1)")],
        now=NOW,
    )
    assert (result.stored, result.skipped) == (0, 2)
