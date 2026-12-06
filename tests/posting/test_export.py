"""The read-only export the metrics app pulls from."""

from __future__ import annotations

from datetime import date, datetime

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from hub.posting.config import Settings, settings
from hub.posting.models import AccountSnapshot, EngagementSnapshot, PublishedPost

TOKEN = "metrics-test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(settings, "metrics_api_token", TOKEN)
    monkeypatch.setattr(settings, "curator_api_token", "curator-test-token-0123456789")
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver") as c:
        yield c


async def _seed(session):
    thread = PublishedPost(
        platform="bluesky", external_id="at://a/1", posted_at=datetime(2026, 9, 1, 10, 0),
        content_type="custom_text", text_sent="first", status="live",
        extra={
            "thread": {"ids": ["at://a/1", "at://a/2"], "total": 2},
            "response": {"thread": {"posts": ["first", "second"], "ids": ["at://a/1"]}},
        },
    )
    plain = PublishedPost(
        platform="mastodon", external_id="9", posted_at=datetime(2026, 9, 20, 10, 0),
        content_type="quote", text_sent="a quote", status="removed", origin="system",
    )
    session.add_all([thread, plain])
    await session.flush()
    session.add_all([
        EngagementSnapshot(
            published_post_id=thread.id, platform="bluesky", checkpoint=7,
            fetched_at=datetime(2026, 9, 8, 10, 0), likes=5, reposts=1, replies=2, quotes=0, views=None,
            extra={"thread_posts": 2, "thread_read": "2 of 2", "own_replies": 1, "reach": 120,
                   "head": {"likes": 3, "reposts": 1, "replies": 0, "quotes": 0, "views": None, "saves": None}},
        ),
        EngagementSnapshot(published_post_id=plain.id, platform="mastodon", checkpoint=0,
                           fetched_at=datetime(2026, 9, 21, 10, 0), likes=0),
        AccountSnapshot(platform="bluesky", day=date(2026, 9, 1), taken_at=datetime(2026, 9, 1, 3, 0), followers=40),
        AccountSnapshot(platform="bluesky", day=date(2026, 9, 10), taken_at=datetime(2026, 9, 10, 3, 0), followers=44),
    ])
    await session.commit()


@pytest.mark.parametrize("path", ["/api/export/posts", "/api/export/engagement", "/api/export/followers", "/api/export/ping"])
async def test_needs_the_metrics_token(client, path):
    assert (await client.get(path)).status_code == 401
    assert (await client.get(path, headers={"Authorization": "Bearer nope"})).status_code == 401
    # The curator's token opens nothing here, nor the login.
    assert (await client.get(path, headers={"Authorization": "Bearer curator-test-token-0123456789"})).status_code == 401
    assert (await client.get(path, headers=AUTH)).status_code == 200


async def test_off_without_a_token(client, monkeypatch):
    monkeypatch.setattr(settings, "metrics_api_token", "")
    assert (await client.get("/api/export/ping", headers=AUTH)).status_code == 503


async def test_the_metrics_token_does_not_open_the_curator_api(client):
    assert (await client.get("/api/curator/posts?ids=1", headers=AUTH)).status_code == 401


def test_the_two_tokens_must_differ():
    with pytest.raises(ValueError, match="must differ"):
        Settings(_env_file=None, metrics_api_token="same", curator_api_token="same")


async def test_posts_show_threads_whole_and_removed_posts(client, session):
    await _seed(session)
    body = (await client.get("/api/export/posts", headers=AUTH)).json()
    first, second = body["items"]
    assert first["kind"] == "thread" and first["kind_label"] == "Thread" and first["thread_posts"] == 2
    assert second["kind_label"] == "Quote (text)"
    assert first["text"] == "first\n\nsecond"
    assert first["posted_at"] == "2026-09-01T10:00:00+00:00"
    assert second["status"] == "removed" and second["thread_posts"] is None
    assert body["more"] is False and body["next_after_id"] == second["id"]


async def test_posts_page_by_id_and_re_read_a_recent_window(client, session):
    await _seed(session)
    page = (await client.get("/api/export/posts?limit=1", headers=AUTH)).json()
    assert page["more"] is True and len(page["items"]) == 1
    rest = (await client.get(f"/api/export/posts?after_id={page['next_after_id']}", headers=AUTH)).json()
    assert [i["platform"] for i in rest["items"]] == ["mastodon"]
    recent = (await client.get("/api/export/posts?since=2026-09-15T00:00:00Z", headers=AUTH)).json()
    assert [i["platform"] for i in recent["items"]] == ["mastodon"]


async def test_engagement_keeps_null_distinct_from_zero_and_reports_thread_facts(client, session):
    await _seed(session)
    first, second = (await client.get("/api/export/engagement", headers=AUTH)).json()["items"]
    assert first["views"] is None and first["likes"] == 5 and first["checkpoint"] == 7
    assert (first["thread_posts"], first["thread_read"], first["own_replies"]) == (2, 2, 1)
    assert first["head"]["likes"] == 3 and first["reach"] == 120
    assert second["reach"] is None  # not reported is not zero
    assert second["likes"] == 0 and second["views"] is None and second["head"] is None
    assert second["checkpoint"] == 0 and second["fetched_at"] == "2026-09-21T10:00:00+00:00"


async def test_followers_by_cursor_and_since(client, session):
    await _seed(session)
    every = (await client.get("/api/export/followers", headers=AUTH)).json()["items"]
    assert [(i["day"], i["followers"]) for i in every] == [("2026-09-01", 40), ("2026-09-10", 44)]
    recent = (await client.get("/api/export/followers?since=2026-09-05", headers=AUTH)).json()["items"]
    assert [i["day"] for i in recent] == ["2026-09-10"]


async def test_limit_is_bounded(client):
    assert (await client.get("/api/export/posts?limit=0", headers=AUTH)).status_code == 422
    assert (await client.get("/api/export/posts?limit=100000", headers=AUTH)).status_code == 422


async def test_posts_carry_links_recorded_or_worked_out(client, session):
    from hub.posting.models import ScheduledPost

    scheduled = ScheduledPost(source="manual", content_type="news_link", custom_text="see this",
                              platforms={"facebook": {}}, scheduled_time=datetime(2026, 9, 1, 9, 0), status="posted",
                              options={"link": "https://news.test/a", "news": {"link": "https://news.test/a", "source": " AP News "}})
    session.add(scheduled)
    await session.flush()
    session.add_all([
        # Recorded at send time.
        PublishedPost(platform="threads", external_id="r1", posted_at=datetime(2026, 9, 2, 10, 0), text_sent="x",
                      status="live", extra={"links": 1, "link_placement": "comment", "card": {"layout": "overlay"}}),
        PublishedPost(platform="threads", external_id="r2", posted_at=datetime(2026, 9, 2, 11, 0), text_sent="no link",
                      status="live", extra={"links": 0}),
        # Older rows: from the post's options (the link went in a comment, so not in the text) ...
        PublishedPost(post_id=scheduled.id, platform="facebook", external_id="o1", posted_at=datetime(2026, 9, 1, 10, 0),
                      text_sent="see this", status="live"),
        # ... or from the text, for a post made by hand.
        PublishedPost(platform="mastodon", external_id="m1", posted_at=datetime(2026, 9, 3, 10, 0), origin="manual",
                      text_sent="read https://a.test/x and http://b.test", status="live"),
    ])
    await session.commit()
    items = {i["external_id"]: i for i in (await client.get("/api/export/posts", headers=AUTH)).json()["items"]}
    assert (items["r1"]["link_count"], items["r1"]["link_placement"], items["r1"]["card_layout"]) == (1, "comment", "overlay")
    assert (items["r2"]["link_count"], items["r2"]["link_placement"]) == (0, None)
    assert (items["o1"]["link_count"], items["o1"]["link_placement"]) == (1, None)
    assert (items["m1"]["link_count"], items["m1"]["link_placement"], items["m1"]["card_layout"]) == (2, None, None)
    assert items["o1"]["link_urls"] == ["https://news.test/a"]  # in a comment, so only the options know it
    assert items["m1"]["link_urls"] == ["https://a.test/x", "http://b.test"]
    assert items["r2"]["link_urls"] == []
    assert items["o1"]["news_source"] == "AP News" and items["m1"]["news_source"] is None
