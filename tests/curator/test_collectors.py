from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from hub.curator.collection import (
    NEWSAPI_USAGE_KEY,
    collect_articles,
    collect_trends,
    get_state,
    set_state,
)
from hub.curator.collectors import google_trends, newsapi, rss
from hub.curator.collectors.base import CollectorError
from hub.curator.models import Article, Trend
from tests.curator.conftest import NOW, fixture_bytes, make_source, mock_client


def test_parse_feed_reads_items_and_drops_linkless():
    items = rss.parse_feed(fixture_bytes("feed.xml"))
    titles = [item.title for item in items]
    assert titles == [
        "Fed holds interest rates steady as inflation cools",
        "NATO ministers meet in Brussels",
        "A script link",  # kept here; ingest refuses the URL
    ]
    assert items[0].published_at == datetime(2026, 9, 29, 13, 30, tzinfo=UTC)
    # -0400 converted to UTC.
    assert items[1].published_at == datetime(2026, 9, 29, 13, 0, tzinfo=UTC)


def test_parse_feed_rejects_garbage():
    with pytest.raises(CollectorError):
        rss.parse_feed(b"<html><body>Not a feed</body></html><<<")


async def test_fetch_feed_reports_http_errors():
    async with mock_client(lambda request: httpx.Response(404)) as client:
        with pytest.raises(CollectorError, match="404"):
            await rss.fetch_feed(client, "https://example.com/feed")


def test_newsapi_parse_strips_truncation_and_skips_removed():
    items = newsapi.parse_articles(
        [
            {"source": {"name": "Reuters"}, "title": "Fed decision",
             "url": "https://reuters.com/fed", "description": "The Fed decided.",
             "content": "The Federal Reserve on Wednesday… [+2345 chars]",
             "publishedAt": "2026-09-29T12:00:00Z"},
            {"source": {"name": None}, "title": "[Removed]", "url": "https://removed.com"},
        ]
    )
    assert len(items) == 1
    assert items[0].content == "The Federal Reserve on Wednesday"
    assert items[0].publisher == "Reuters"
    assert items[0].published_at == datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


async def test_newsapi_sends_key_in_header_not_url():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-api-key")
        return httpx.Response(200, json={"status": "ok", "articles": []})

    async with mock_client(handler) as client:
        await newsapi.search(client, "secret-key", "fed", since=None)
    assert seen["key"] == "secret-key"
    assert "secret-key" not in seen["url"]


async def test_newsapi_error_names_the_code():
    body = {"status": "error", "code": "rateLimited", "message": "Too many requests."}
    async with mock_client(lambda r: httpx.Response(429, json=body)) as client:
        with pytest.raises(CollectorError, match="rateLimited"):
            await newsapi.search(client, "k", "fed", since=None)


def test_parse_trends_and_traffic():
    trends = google_trends.parse_trends(fixture_bytes("trends.xml"))
    assert [(t.name, t.rank, t.volume) for t in trends] == [
        ("jerome powell", 1, 200_000),
        ("texans", 2, 50_000),
        ("nba", 3, 2_000),
        ("no traffic figure", 4, None),
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10,000+", 10_000), ("2K+", 2_000), ("1.5M+", 1_500_000), ("500", 500),
     ("", None), (None, None), ("lots", None)],
)
def test_parse_traffic(raw, expected):
    assert google_trends.parse_traffic(raw) == expected


# --- Collection runs ---------------------------------------------------------


async def test_one_failing_source_does_not_stop_the_others(session, settings):
    good = await make_source(session, "Good", config={"url": "https://good.example/feed"})
    bad = await make_source(session, "Bad", config={"url": "https://bad.example/feed"})

    def handler(request):
        if request.url.host == "bad.example":
            return httpx.Response(500)
        return httpx.Response(200, content=fixture_bytes("feed.xml"))

    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)

    assert [s.name for s in report.failed] == ["Bad"]
    assert report.totals.stored == 2
    await session.refresh(bad)
    await session.refresh(good)
    assert "500" in bad.last_error
    assert bad.last_checked == NOW
    assert good.last_error is None


async def test_a_recovered_source_clears_its_error(session, settings):
    source = await make_source(session)
    source.last_error = "old failure"
    await session.commit()
    async with mock_client(lambda r: httpx.Response(200, content=fixture_bytes("feed.xml"))) as c:
        await collect_articles(session, c, settings, now=NOW)
    await session.refresh(source)
    assert source.last_error is None


async def test_inactive_and_publisher_sources_are_not_fetched(session, settings):
    await make_source(session, "Off", is_active=False)
    await make_source(session, "KUT", source_type="publisher", config={})
    calls = []

    def handler(request):
        calls.append(request.url)
        return httpx.Response(200, content=fixture_bytes("feed.xml"))

    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert calls == []
    assert report.sources == []


async def test_dry_run_writes_nothing(session, settings):
    source = await make_source(session)
    async with mock_client(lambda r: httpx.Response(200, content=fixture_bytes("feed.xml"))) as c:
        report = await collect_articles(session, c, settings, dry_run=True, now=NOW)
    assert report.sources[0].fetched == 3
    assert await session.scalar(select(func.count(Article.id))) == 0
    await session.refresh(source)
    assert source.last_checked is None


async def test_newsapi_without_key_is_an_error_on_the_source(session, settings):
    source = await make_source(session, "NewsAPI: Fed", source_type="newsapi",
                               config={"query": "fed"})
    async with mock_client(lambda r: httpx.Response(500)) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert "NEWSAPI_KEY" in report.sources[0].error
    await session.refresh(source)
    assert "NEWSAPI_KEY" in source.last_error


async def test_newsapi_budget_is_counted_and_enforced(session, settings):
    settings = settings.model_copy(update={"newsapi_key": "k", "newsapi_daily_budget": 2})
    await make_source(session, "Q1", source_type="newsapi", config={"query": "a"})
    await make_source(session, "Q2", source_type="newsapi", config={"query": "b"})
    await make_source(session, "Q3", source_type="newsapi", config={"query": "c"})
    body = {"status": "ok", "articles": [
        {"source": {"name": "Pub"}, "title": "Story", "url": "https://pub.example/1"}]}
    calls = []

    def handler(request):
        calls.append(request.url.params["q"])
        return httpx.Response(200, json=body)

    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)

    assert calls == ["a", "b"]
    assert "budget" in report.sources[2].error
    assert (await get_state(session, NEWSAPI_USAGE_KEY))["count"] == 2


async def test_newsapi_budget_resets_on_a_new_day(session, settings):
    settings = settings.model_copy(update={"newsapi_key": "k", "newsapi_daily_budget": 1})
    await set_state(session, NEWSAPI_USAGE_KEY,
                    {"date": (NOW - timedelta(days=1)).date().isoformat(), "count": 1})
    await session.commit()
    await make_source(session, "Q", source_type="newsapi", config={"query": "a"})
    async with mock_client(
        lambda r: httpx.Response(200, json={"status": "ok", "articles": []})
    ) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert report.sources[0].error is None


async def test_newsapi_asks_only_for_articles_since_last_check(session, settings):
    settings = settings.model_copy(update={"newsapi_key": "k"})
    source = await make_source(session, "Q", source_type="newsapi", config={"query": "a"})
    source.last_checked = datetime(2026, 9, 29, 10, 0)
    await session.commit()
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        return httpx.Response(200, json={"status": "ok", "articles": []})

    async with mock_client(handler) as client:
        await collect_articles(session, client, settings, now=NOW)
    assert seen["from"] == "2026-09-29T10:00:00"


async def test_collect_trends_stores_ranked_rows(session, settings):
    settings = settings.model_copy(update={"trend_sources": "google"})
    async with mock_client(
        lambda r: httpx.Response(200, content=fixture_bytes("trends.xml"))
    ) as client:
        count, error = await collect_trends(session, client, settings, now=NOW)
    assert (count, error) == (4, None)
    rows = (await session.scalars(select(Trend).order_by(Trend.rank))).all()
    assert rows[0].name == "jerome powell"
    assert rows[0].detected_at == NOW


async def test_collect_trends_failure_is_recorded_not_raised(session, settings):
    settings = settings.model_copy(update={"trend_sources": "google"})
    async with mock_client(lambda r: httpx.Response(503)) as client:
        count, error = await collect_trends(session, client, settings, now=NOW)
    assert count == 0
    assert "503" in error
    status = await get_state(session, "trends_status")
    assert status["error"] == error
    assert "503" in status["feeds"]["google"]["error"]

