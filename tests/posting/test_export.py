"""The read-only pages the metrics part pulls (``services/export.py``)."""

from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from hub.metrics.config import Settings as MetricsSettings
from hub.metrics.posting_client import PostingClient
from hub.posting.models import AccountSnapshot, EngagementSnapshot, PublishedPost
from hub.posting.services import export as export_service


@pytest.fixture
def export(engine):
    """One page of a stream, each in a session of its own, as the metrics part reads them."""
    sessions = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def page(stream, **params):
        async with sessions() as db:
            return await export_service.page(db, stream, **params)

    return page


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


async def test_posts_show_threads_whole_and_removed_posts(export, session):
    await _seed(session)
    body = await export("posts")
    first, second = body["items"]
    assert first["kind"] == "thread" and first["kind_label"] == "Thread" and first["thread_posts"] == 2
    assert second["kind_label"] == "Quote (text)"
    assert first["text"] == "first\n\nsecond"
    assert first["posted_at"] == "2026-09-01T10:00:00+00:00"
    assert second["status"] == "removed" and second["thread_posts"] is None
    assert body["more"] is False and body["next_after_id"] == second["id"]


async def test_posts_page_by_id_and_re_read_a_recent_window(export, session):
    await _seed(session)
    page = await export("posts", limit=1)
    assert page["more"] is True and len(page["items"]) == 1
    rest = await export("posts", after_id=page["next_after_id"])
    assert [i["platform"] for i in rest["items"]] == ["mastodon"]
    recent = await export("posts", since="2026-09-15T00:00:00+00:00")
    assert [i["platform"] for i in recent["items"]] == ["mastodon"]


async def test_engagement_keeps_null_distinct_from_zero_and_reports_thread_facts(export, session):
    await _seed(session)
    first, second = (await export("engagement"))["items"]
    assert first["views"] is None and first["likes"] == 5 and first["checkpoint"] == 7
    assert (first["thread_posts"], first["thread_read"], first["own_replies"]) == (2, 2, 1)
    assert first["head"]["likes"] == 3 and first["reach"] == 120
    assert second["reach"] is None  # not reported is not zero
    assert second["likes"] == 0 and second["views"] is None and second["head"] is None
    assert second["checkpoint"] == 0 and second["fetched_at"] == "2026-09-21T10:00:00+00:00"


async def test_followers_by_cursor_and_since(export, session):
    await _seed(session)
    every = (await export("followers"))["items"]
    assert [(i["day"], i["followers"]) for i in every] == [("2026-09-01", 40), ("2026-09-10", 44)]
    recent = (await export("followers", since="2026-09-05"))["items"]
    assert [i["day"] for i in recent] == ["2026-09-10"]


async def test_limit_is_bounded_and_a_stream_is_named(export, session):
    await _seed(session)
    assert len((await export("posts", limit=0))["items"]) == 1
    assert len((await export("posts", limit=100000))["items"]) == 2
    with pytest.raises(ValueError, match="No stream"):
        await export("nonsense")
    with pytest.raises(ValueError, match="takes no since"):
        await export("engagement", since="2026-09-01")


async def test_the_metrics_client_reads_these_pages_in_process(session):
    """The metrics part's client against the real export, through posting's own session factory."""
    await _seed(session)
    async with PostingClient(MetricsSettings(_env_file=None, posting_page_size=1)) as client:
        pages = [p async for p in client.pages("posts")]
        followers = [p async for p in client.pages("followers", since="2026-09-05")]
    assert [len(p["items"]) for p in pages] == [1, 1] and pages[-1]["more"] is False
    assert [i["day"] for p in followers for i in p["items"]] == ["2026-09-10"]


async def test_posts_carry_links_recorded_or_worked_out(export, session):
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
    items = {i["external_id"]: i for i in (await export("posts"))["items"]}
    assert (items["r1"]["link_count"], items["r1"]["link_placement"], items["r1"]["card_layout"]) == (1, "comment", "overlay")
    assert (items["r2"]["link_count"], items["r2"]["link_placement"]) == (0, None)
    assert (items["o1"]["link_count"], items["o1"]["link_placement"]) == (1, None)
    assert (items["m1"]["link_count"], items["m1"]["link_placement"], items["m1"]["card_layout"]) == (2, None, None)
    assert items["o1"]["link_urls"] == ["https://news.test/a"]  # in a comment, so only the options know it
    assert items["m1"]["link_urls"] == ["https://a.test/x", "http://b.test"]
    assert items["r2"]["link_urls"] == []
    assert items["o1"]["news_source"] == "AP News" and items["m1"]["news_source"] is None
