"""Scheduling a post for later: the times, the hand-off, moving and cancelling."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.curator import posting
from hub.curator.droplet import DropletRejected
from hub.curator.models import PublishedPost
from hub.curator.timeutils import (
    format_local_input,
    local_to_utc,
    parse_local_input,
    quick_pick,
)
from tests.curator.conftest import NOW, make_article, make_source
from tests.curator.fakes import FakeDroplet

CHICAGO = ZoneInfo("America/Chicago")


@pytest.fixture
def posting_settings(settings):
    return settings.model_copy(update={
        "droplet_url": "https://droplet.test",
        "curator_api_token": "tok",
        "droplet_wake_seconds": 10.0,
    })


async def fresh(session, post_id):
    return await session.get(PublishedPost, post_id, populate_existing=True)


async def _post(session, *, status="sending", scheduled_for=None, **fields):
    source = await make_source(session, f"Src {uuid.uuid4().hex[:6]}")
    source.attribution = "Reuters"
    article = await make_article(session, source, "Fed holds rates",
                                 url=f"https://news.test/{uuid.uuid4().hex[:8]}")
    post = PublishedPost(
        article_id=article.id, idempotency_key=uuid.uuid4().hex, status=status,
        text="The Fed held rates, according to Reuters.", hashtags=["Economy"],
        topic="Economy", approved_at=NOW, scheduled_for=scheduled_for,
        platforms={"bluesky": {}}, **fields,
    )
    session.add(post)
    await session.commit()
    return post


# --- times ----------------------------------------------------------------------


def test_local_time_becomes_utc_on_either_side_of_the_clocks_going_back():
    # 1 November 2026 is the fall-back Sunday in Chicago: 8am is 13:00 UTC the
    # day before and 14:00 UTC the day after.
    assert local_to_utc(datetime(2026, 10, 31, 8, 0), CHICAGO) == datetime(2026, 10, 31, 13, 0)
    assert local_to_utc(datetime(2026, 11, 2, 8, 0), CHICAGO) == datetime(2026, 11, 2, 14, 0)


def test_a_time_in_the_spring_gap_reads_as_the_wall_clock_would():
    # 2:30 on 14 March 2027 never happens in Chicago; it lands at 3:30 CDT.
    assert local_to_utc(datetime(2027, 3, 14, 2, 30), CHICAGO) == datetime(2027, 3, 14, 8, 30)


def test_picker_values_round_trip():
    assert parse_local_input("2026-10-02T08:30", CHICAGO) == datetime(2026, 10, 2, 13, 30)
    assert format_local_input(datetime(2026, 10, 2, 13, 30), CHICAGO) == "2026-10-02T08:30"
    assert parse_local_input("  ", CHICAGO) is None
    with pytest.raises(ValueError):
        parse_local_input("next tuesday", CHICAGO)


def test_quick_picks():
    morning = datetime(2026, 9, 29, 15, 0, 30)  # 10:00 CDT
    assert quick_pick("1h", morning, CHICAGO) == datetime(2026, 9, 29, 16, 0)
    assert quick_pick("tonight", morning, CHICAGO) == datetime(2026, 9, 30, 0, 0)
    assert quick_pick("tomorrow", morning, CHICAGO) == datetime(2026, 9, 30, 13, 0)
    assert quick_pick("someday", morning, CHICAGO) is None


def test_tonight_after_seven_means_tomorrow_night():
    evening = datetime(2026, 9, 30, 1, 30)  # 20:30 CDT on the 29th
    assert quick_pick("tonight", evening, CHICAGO) == datetime(2026, 10, 1, 0, 0)


def test_tomorrow_morning_across_the_clocks_going_back():
    saturday = datetime(2026, 10, 31, 20, 0)  # 15:00 CDT
    assert quick_pick("tomorrow", saturday, CHICAGO) == datetime(2026, 11, 1, 14, 0)


def test_a_schedule_time_must_be_ahead_and_within_a_year():
    with pytest.raises(posting.EditRejected, match="Pick"):
        posting.check_schedule_time(None, NOW)
    with pytest.raises(posting.EditRejected, match="passed"):
        posting.check_schedule_time(NOW + timedelta(seconds=30), NOW)
    with pytest.raises(posting.EditRejected, match="year"):
        posting.check_schedule_time(NOW + timedelta(days=400), NOW)
    later = NOW + timedelta(hours=3)
    assert posting.check_schedule_time(later, NOW) == later


# --- the hand-off -----------------------------------------------------------------


async def test_the_payload_carries_the_time_in_utc(session):
    post = await _post(session, scheduled_for=datetime(2026, 10, 2, 13, 0))
    post = await fresh(session, post.id)  # with its article loaded
    assert posting.payload_for(post)["scheduled_time"] == "2026-10-02T13:00:00+00:00"
    post.scheduled_for = None
    assert posting.payload_for(post)["scheduled_time"] is None


async def test_a_scheduled_send_wakes_hands_over_and_does_not_wait(db, session, posting_settings):
    post = await _post(session, scheduled_for=NOW + timedelta(days=1))
    post_id = post.id
    fake = FakeDroplet()
    report = await posting.send_posts(db, fake.client(posting_settings), [post_id], now=NOW)

    assert report.queued == [post_id]
    assert fake.calls == ["GET /health", "sleep 10", "POST /api/curator/posts"]
    assert fake.submitted[0]["scheduled_time"] == "2026-09-30T15:00:00+00:00"
    post = await fresh(session, post_id)
    assert post.status == "scheduled"
    assert post.droplet_post_id == 100


async def test_refresh_keeps_it_scheduled_until_the_droplet_posts_it(db, session, posting_settings):
    post = await _post(session, scheduled_for=NOW + timedelta(hours=2))
    post_id = post.id
    fake = FakeDroplet()
    client = fake.client(posting_settings)
    await posting.send_posts(db, client, [post_id], now=NOW)

    assert await posting.refresh_statuses(session, client, now=NOW) == 0
    assert (await fresh(session, post_id)).status == "scheduled"

    # Its time has come but the droplet has not finished: going out now.
    assert await posting.refresh_statuses(session, client, now=NOW + timedelta(hours=3)) == 1
    assert (await fresh(session, post_id)).status == "queued"

    fake.post_it(100)
    await posting.refresh_statuses(session, client, now=NOW + timedelta(hours=3))
    post = await fresh(session, post_id)
    assert post.status == "posted"
    assert post.results["platforms"]["bluesky"]["permalink"] == "https://bluesky.test/1"


async def test_sync_reads_back_scheduled_posts(db, session, posting_settings):
    post = await _post(session, scheduled_for=NOW + timedelta(hours=2))
    post_id = post.id
    fake = FakeDroplet()
    client = fake.client(posting_settings)
    await posting.send_posts(db, client, [post_id], now=NOW)
    fake.post_it(100)
    await posting.sync(db, client, now=NOW + timedelta(hours=2, minutes=1))
    assert (await fresh(session, post_id)).status == "posted"


# --- moving and cancelling ----------------------------------------------------------


async def _scheduled(db, session, posting_settings, fake):
    post = await _post(session, scheduled_for=NOW + timedelta(hours=2))
    post_id = post.id
    await posting.send_posts(db, fake.client(posting_settings), [post_id], now=NOW)
    return await fresh(session, post_id)


async def test_reschedule_moves_it_on_the_droplet_then_here(db, session, posting_settings):
    fake = FakeDroplet()
    post = await _scheduled(db, session, posting_settings, fake)
    later = NOW + timedelta(days=1, hours=5)
    await posting.reschedule(session, fake.client(posting_settings), post, later, now=NOW)
    assert fake.posts[100]["scheduled_time"] == "2026-09-30T20:00:00"
    post = await fresh(session, post.id)
    assert post.scheduled_for == later
    assert post.status == "scheduled"


async def test_a_bad_time_never_reaches_the_droplet(db, session, posting_settings):
    fake = FakeDroplet()
    post = await _scheduled(db, session, posting_settings, fake)
    before = list(fake.calls)
    with pytest.raises(posting.EditRejected):
        await posting.reschedule(session, fake.client(posting_settings), post,
                                 NOW - timedelta(hours=1), now=NOW)
    assert fake.calls == before


async def test_a_post_already_sent_cannot_be_moved(db, session, posting_settings):
    fake = FakeDroplet()
    post = await _scheduled(db, session, posting_settings, fake)
    post_id, was = post.id, post.scheduled_for
    fake.post_it(100)
    with pytest.raises(DropletRejected):
        await posting.reschedule(session, fake.client(posting_settings), post,
                                 NOW + timedelta(days=1), now=NOW)
    await session.rollback()
    assert (await fresh(session, post_id)).scheduled_for == was


async def test_cancel_returns_it_to_drafts_with_a_new_key(db, session, posting_settings):
    fake = FakeDroplet()
    post = await _scheduled(db, session, posting_settings, fake)
    post_id, old_key = post.id, post.idempotency_key
    client = fake.client(posting_settings)
    await posting.cancel(session, client, post)

    assert fake.posts[100]["status"] == "cancelled"
    post = await fresh(session, post_id)
    assert post.status == "draft"
    assert post.idempotency_key != old_key
    assert post.droplet_post_id is None and post.scheduled_for is None

    # Approved again, it is a new post on the droplet, not the cancelled one.
    post.status = "sending"
    await session.commit()
    await posting.send_posts(db, client, [post_id], follow_up=False, now=NOW)
    post = await fresh(session, post_id)
    assert post.droplet_post_id == 101
    assert post.status == "queued"


async def test_an_edit_made_on_the_droplet_becomes_the_approved_text(db, session, posting_settings):
    from hub.curator import drafting

    post = await _post(session, scheduled_for=NOW + timedelta(hours=2), body="The model's draft.")
    post_id = post.id
    fake = FakeDroplet()
    client = fake.client(posting_settings)
    await posting.send_posts(db, client, [post_id], now=NOW)

    # Read back with no edit: nothing changes.
    fake.posts[100]["content"] = {"text": "The Fed held rates, according to Reuters.",
                                  "headline": None, "platforms": {"bluesky": {}}, "edited_at": None}
    await posting.refresh_statuses(session, client, now=NOW)
    post = await fresh(session, post_id)
    assert "edited_on_droplet" not in (post.results or {})

    fake.posts[100]["content"] = {"text": "Rates stay put, Reuters reports.", "headline": "Fed holds",
                                  "platforms": {"mastodon": {}}, "edited_at": "2026-09-29T16:00:00"}
    fake.post_it(100)
    await posting.refresh_statuses(session, client, now=NOW + timedelta(hours=3))

    post = await fresh(session, post_id)
    assert post.status == "posted", "an edit read back in the same sync that sees it go out"
    assert post.text == "Rates stay put, Reuters reports."
    assert post.headline == "Fed holds"
    assert post.platforms == {"mastodon": {}}
    assert post.body == "The model's draft.", "the model's own draft is kept for comparison"
    assert post.results["edited_on_droplet"] == "2026-09-29T16:00:00"
    assert "Rates stay put, Reuters reports." in await drafting.approved_examples(session)


async def test_a_posts_numbers_are_kept_from_every_reading(db, session, posting_settings):
    post = await _post(session, body="Draft.")
    post_id = post.id
    fake = FakeDroplet()
    client = fake.client(posting_settings)
    await posting.send_posts(db, client, [post_id], now=NOW)
    await posting.refresh_statuses(session, client, now=NOW)
    post = await fresh(session, post_id)
    assert post.status == "posted"
    post.posted_at = NOW
    await session.commit()

    # An older droplet reports no numbers: nothing is written.
    assert await posting.refresh_engagement(session, client, now=NOW) == 0

    day1 = {"checkpoint": 1, "fetched_at": "2026-10-01T15:00:00", "likes": 4, "reposts": 1,
            "replies": 0, "quotes": None, "views": None, "saves": None}
    day7 = {**day1, "checkpoint": 7, "fetched_at": "2026-10-07T15:00:00", "likes": 19}
    fake.posts[100]["platforms"]["bluesky"].update(live=True, engagement=[day1])
    assert await posting.refresh_engagement(session, client, now=NOW) == 1
    fake.posts[100]["platforms"]["bluesky"]["engagement"] = [day1, day7]
    fake.posts[100]["platforms"]["mastodon"] = {"status": "success", "live": False, "engagement": []}
    assert await posting.refresh_engagement(session, client, now=NOW + timedelta(days=7)) == 1
    assert await posting.refresh_engagement(session, client, now=NOW + timedelta(days=7)) == 0, "unchanged"

    post = await fresh(session, post_id)
    assert [r["likes"] for r in post.metrics["bluesky"]["readings"]] == [4, 19]
    assert post.metrics["mastodon"] == {"live": False, "readings": []}
    assert post.metrics_updated_at == NOW + timedelta(days=7)
    assert posting.latest_reading(post, "bluesky")["checkpoint"] == 7

    # Long after the last reading, the post is no longer asked about.
    asked = len(fake.calls)
    await posting.refresh_engagement(session, client, now=NOW + timedelta(days=posting.ENGAGEMENT_DAYS + 1))
    assert len(fake.calls) == asked
