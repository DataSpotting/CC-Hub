"""The pick box of reasons on a rating: what is stored, what is refused, where it shows."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from curator import posting
from curator.articles import RatingRejected, rate_article, reasons_from
from curator.models import RATING_REASONS, ArticleRating, PublishedPost
from curator.tests.conftest import NOW, make_article, make_source

LOCAL = {"origin": "http://127.0.0.1:8001"}


def test_the_reason_list_is_fixed_and_unique():
    assert len(RATING_REASONS) == len(set(RATING_REASONS))
    assert "good analysis" in RATING_REASONS and "too much opinion" in RATING_REASONS


def test_picks_are_kept_in_order_without_repeats():
    assert reasons_from(["factual", "clickbait", "factual"]) == ["factual", "clickbait"]
    assert reasons_from(None) == [] and reasons_from([]) == []


def test_an_unknown_reason_is_refused():
    with pytest.raises(RatingRejected, match="Unknown reason"):
        reasons_from(["factual", "made up"])


async def test_a_rating_stores_its_reasons(session):
    source = await make_source(session, "Reasons Feed")
    article = await make_article(session, source, "A story")
    await rate_article(session, article.id, 4, 4, "", reasons=["good analysis"], now=NOW)
    await session.commit()

    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article.id))
    assert stored == ["good analysis"]


async def test_a_rating_with_no_reasons_stores_none(session):
    source = await make_source(session, "Quiet Feed")
    article = await make_article(session, source, "Another story")
    await rate_article(session, article.id, 3, 3, "just a note", now=NOW)
    await session.commit()

    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article.id))
    assert stored is None


async def test_an_unknown_reason_stores_no_rating(session):
    source = await make_source(session, "Refused Feed")
    article = await make_article(session, source, "Refused story")
    with pytest.raises(RatingRejected):
        await rate_article(session, article.id, 2, 2, "", reasons=["nope"], now=NOW)
    count = await session.scalar(select(ArticleRating.id).where(
        ArticleRating.article_id == article.id))
    assert count is None


async def test_rejecting_as_not_worth_posting_records_the_reasons(session):
    source = await make_source(session, "Reject Feed")
    article = await make_article(session, source, "Rejected story")
    post = PublishedPost(article_id=article.id, idempotency_key="reason-key", status="draft")
    session.add(post)
    await session.commit()

    await posting.reject(session, post, "", not_newsworthy=True,
                         reasons=["too local", "old news"])

    rating = await session.scalar(select(ArticleRating).where(
        ArticleRating.article_id == article.id))
    assert rating.interest == 2
    assert rating.reasons == ["too local", "old news"]


async def test_the_rate_form_stores_the_ticked_reasons(web, session):
    source = await make_source(session, "Form Feed")
    article = await make_article(session, source, "Form story")
    await session.commit()
    article_id = article.id

    response = await web.post(
        f"/articles/{article_id}/rate", headers=LOCAL,
        data={"interest": "5", "factuality": "4", "feedback": "",
              "reasons": ["good analysis", "factual"]},
    )
    assert response.status_code == 303

    await session.rollback()
    session.expire_all()
    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article_id))
    assert stored == ["good analysis", "factual"]


async def test_the_articles_page_offers_every_reason(web, session):
    source = await make_source(session, "Page Feed")
    await make_article(session, source, "Page story")
    await session.commit()

    response = await web.get("/?days=0")
    assert response.status_code == 200
    for reason in RATING_REASONS:
        assert f'value="{reason}"' in response.text
