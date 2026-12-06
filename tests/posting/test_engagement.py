"""Reading posts' numbers back, matching the accounts, and the Results page."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.models import EngagementSnapshot, PublishedPost, ScheduledPost
from hub.posting.services import engagement_service as eng
from hub.posting.services.platforms import (
    bluesky,
    facebook,
    instagram,
    mastodon,
    reddit,
    threads,
)
from hub.posting.services.platforms.base import (
    Metrics,
    PlatformError,
    PostGone,
    RemotePost,
)
from hub.posting.timeutils import utcnow

DAY = timedelta(days=1)
T0 = datetime(2026, 9, 1, 12, 0)


# --- When a reading is due ---------------------------------------------------------


def test_checkpoints_fall_one_seven_fifteen_and_thirty_days_after():
    taken: set[int] = set()
    assert eng.due_checkpoint(T0, taken, T0 + 0.5 * DAY) is None
    assert eng.next_check_at(T0, taken, T0) == T0 + DAY
    assert eng.due_checkpoint(T0, taken, T0 + DAY) == 1
    taken.add(1)
    assert eng.due_checkpoint(T0, taken, T0 + 3 * DAY) is None
    assert eng.next_check_at(T0, taken, T0 + 3 * DAY) == T0 + 7 * DAY
    for day in (7, 15, 30):
        assert eng.due_checkpoint(T0, taken, T0 + day * DAY) == day
        taken.add(day)
    assert eng.due_checkpoint(T0, taken, T0 + 90 * DAY) is None
    assert eng.next_check_at(T0, taken, T0 + 31 * DAY) is None, "nothing after thirty days"


def test_a_late_first_reading_covers_the_ones_it_missed():
    assert eng.due_checkpoint(T0, set(), T0 + 20 * DAY) == 15
    assert eng.due_checkpoint(T0, {15}, T0 + 20 * DAY) is None
    assert eng.next_check_at(T0, {15}, T0 + 20 * DAY) == T0 + 30 * DAY
    # A refresh is not a checkpoint.
    assert eng.due_checkpoint(T0, {eng.REFRESH}, T0 + DAY) == 1


# --- Each platform, against a fake of its API ------------------------------------


def _mock(monkeypatch, module, name, handler, base="https://fake.test"):
    def make(*_args, **_kwargs):
        return httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(module, name, make)


async def test_bluesky_reads_counts_and_lists_only_its_own_top_level_posts(monkeypatch):
    since = datetime(2026, 9, 20)

    def handler(request):
        params = request.url.params
        if request.url.path.endswith("getPosts"):
            if params["uris"] == "at://gone":
                return httpx.Response(200, json={"posts": []})
            return httpx.Response(200, json={"posts": [{"likeCount": 9, "repostCount": 2, "replyCount": 1, "quoteCount": 0}]})
        assert params["filter"] == "posts_no_replies"
        post = lambda uri, when, **record: {  # noqa: E731
            "uri": uri, "author": {"handle": "me.bsky.social"},
            "record": {"text": uri, "createdAt": when, **record}}
        return httpx.Response(200, json={"feed": [
            {"post": post("at://a/app.bsky.feed.post/1", "2026-09-30T10:00:00.000Z")},
            {"post": post("at://b/app.bsky.feed.post/2", "2026-09-29T10:00:00Z"), "reason": {"$type": "repost"}},
            {"post": post("at://a/app.bsky.feed.post/3", "2026-09-28T10:00:00Z", reply={"parent": {}})},
            {"post": post("at://a/app.bsky.feed.post/4", "2026-09-01T10:00:00Z")},
        ]})

    _mock(monkeypatch, bluesky, "build_appview_client", handler)
    adapter = bluesky.BlueskyAdapter({"handle": "me.bsky.social", "app_password": "x"})
    m = await adapter.fetch_metrics("at://a/app.bsky.feed.post/1")
    assert (m.likes, m.reposts, m.replies, m.quotes, m.views) == (9, 2, 1, 0, None)
    with pytest.raises(PostGone):
        await adapter.fetch_metrics("at://gone")
    listed = await adapter.list_recent(since)
    assert [p.external_id for p in listed] == ["at://a/app.bsky.feed.post/1"]
    assert listed[0].posted_at == datetime(2026, 9, 30, 10, 0)
    assert listed[0].url == "https://bsky.app/profile/me.bsky.social/post/1"


async def test_mastodon_reads_counts_and_leaves_out_its_thread_replies(monkeypatch):
    def handler(request):
        path = request.url.path
        if path == "/api/v1/statuses/404":
            return httpx.Response(404, json={"error": "Record not found"})
        if path.startswith("/api/v1/statuses/"):
            return httpx.Response(200, json={"favourites_count": 5, "reblogs_count": 3, "replies_count": 2})
        if path.endswith("verify_credentials"):
            return httpx.Response(200, json={"id": "77"})
        assert path == "/api/v1/accounts/77/statuses"
        return httpx.Response(200, json=[
            {"id": "1", "created_at": "2026-09-30T10:00:00.000Z", "content": "<p>Hello <b>you</b></p>", "url": "u1"},
            {"id": "2", "created_at": "2026-09-30T10:01:00.000Z", "content": "<p>part 2</p>", "in_reply_to_id": "1"},
            {"id": "3", "created_at": "2026-08-01T10:00:00.000Z", "content": "old"},
        ])

    _mock(monkeypatch, mastodon, "build_client", handler)
    adapter = mastodon.MastodonAdapter({"instance_url": "https://m.test", "access_token": "t"})
    m = await adapter.fetch_metrics("9")
    assert (m.likes, m.reposts, m.replies) == (5, 3, 2)
    with pytest.raises(PostGone):
        await adapter.fetch_metrics("404")
    listed = await adapter.list_recent(datetime(2026, 9, 20))
    assert [(p.external_id, p.text) for p in listed] == [("1", "Hello you")]


async def test_facebook_counts_without_insights_say_which_permission_is_missing(monkeypatch):
    def handler(request):
        path = request.url.path
        if path.endswith("/insights"):
            return httpx.Response(403, json={"error": {"code": 10, "message": "(#10) Requires read_insights"}})
        if path == "/111_222":
            return httpx.Response(200, json={
                "reactions": {"summary": {"total_count": 12}},
                "comments": {"summary": {"total_count": 4}}, "shares": {"count": 3}})
        if path == "/111_999":
            return httpx.Response(400, json={"error": {"code": 100, "error_subcode": 33, "message": "does not exist"}})
        if path == "/111/posts":
            return httpx.Response(200, json={"data": [
                {"id": "111_5", "message": "Hi", "created_time": "2026-09-30T10:00:00+0000", "permalink_url": "p"}]})
        return httpx.Response(404)

    _mock(monkeypatch, facebook, "build_client", handler)
    adapter = facebook.FacebookAdapter({"page_id": "111", "page_access_token": "t"})
    m = await adapter.fetch_metrics("111_222")
    assert (m.likes, m.replies, m.reposts, m.views) == (12, 4, 3, None)
    assert "read_insights" in m.missing
    with pytest.raises(PostGone):
        await adapter.fetch_metrics("111_999")
    (listed,) = await adapter.list_recent(datetime(2026, 9, 20))
    assert listed.external_id == "111_5" and listed.posted_at == datetime(2026, 9, 30, 10, 0)


async def test_facebook_reads_media_views_and_survives_a_retired_metric(monkeypatch):
    """Meta retired post_impressions(_unique) and answers them with code 100,
    whatever the token may do. The reading asks for the replacements, and one
    metric refused costs only itself."""
    asked = []
    retired = set()
    values = {"post_media_view": 90, "post_total_media_view_unique": 70}

    def handler(request):
        if request.url.path.endswith("/insights"):
            metric = request.url.params["metric"]
            asked.append(metric)
            names = metric.split(",")
            if any(n in retired or n not in values for n in names):
                return httpx.Response(400, json={"error": {"code": 100, "message": "(#100) invalid metric"}})
            return httpx.Response(200, json={"data": [
                {"name": n, "period": "lifetime", "values": [{"value": values[n]}]} for n in names]})
        return httpx.Response(200, json={"reactions": {"summary": {"total_count": 1}},
                                         "comments": {"summary": {"total_count": 0}}})

    _mock(monkeypatch, facebook, "build_client", handler)
    adapter = facebook.FacebookAdapter({"page_id": "111", "page_access_token": "t"})
    m = await adapter.fetch_metrics("111_222")
    assert asked == ["post_media_view,post_total_media_view_unique"]
    assert (m.views, m.extra.get("reach"), m.missing) == (90, 70, None)

    asked.clear()
    retired.add("post_total_media_view_unique")
    m = await adapter.fetch_metrics("111_222")
    assert asked == ["post_media_view,post_total_media_view_unique", "post_media_view",
                     "post_total_media_view_unique"]
    assert m.views == 90 and "reach" not in m.extra
    assert "post_total_media_view_unique" in m.missing and "permission" not in m.missing


async def test_a_deleted_facebook_post_is_told_from_a_token_problem(monkeypatch):
    """Facebook answers a deleted Page post with code 10, the same as a token
    that may not read; the Page and the post's bare id tell them apart."""
    code10 = {"error": {"code": 10, "message": "(#10) Object does not exist, cannot be loaded due to missing permission"}}
    state = {"page_reads": True, "post_has_id": False}

    def handler(request):
        path, fields = request.url.path, request.url.params.get("fields")
        if path == "/111":
            return httpx.Response(200, json={"id": "111"}) if state["page_reads"] else httpx.Response(400, json=code10)
        if path == "/111_222" and fields == "id" and state["post_has_id"]:
            return httpx.Response(200, json={"id": "111_222"})
        return httpx.Response(400, json=code10)

    _mock(monkeypatch, facebook, "build_client", handler)
    adapter = facebook.FacebookAdapter({"page_id": "111", "page_access_token": "t"})
    with pytest.raises(PostGone):
        await adapter.fetch_metrics("111_222")

    state["post_has_id"] = True  # it exists; only its numbers are refused
    with pytest.raises(PlatformError):
        await adapter.fetch_metrics("111_222")

    state.update(page_reads=False, post_has_id=False)  # nothing reads: the token
    with pytest.raises(PlatformError):
        await adapter.fetch_metrics("111_222")


def test_a_lifetime_total_wins_over_the_daily_rows_meta_adds():
    """The shape Facebook really answered with: the reach metric twice, the
    lifetime total first and then per day."""
    from hub.posting.services.platforms.meta_graph import _insight_values

    response = httpx.Response(200, json={"data": [
        {"name": "post_media_view", "period": "lifetime", "values": [{"value": 40}]},
        {"name": "post_total_media_view_unique", "period": "lifetime", "values": [{"value": 31}]},
        {"name": "post_total_media_view_unique", "period": "day",
         "values": [{"value": 2, "end_time": "2026-10-01T07:00:00+0000"}, {"value": 9}]},
        {"name": "only_daily", "period": "day", "values": [{"value": 5}]},
    ]})
    assert _insight_values(response) == {
        "post_media_view": 40, "post_total_media_view_unique": 31, "only_daily": 5}


async def test_instagram_and_threads_read_insights_when_the_token_allows(monkeypatch):
    def ig(request):
        if request.url.path.endswith("/insights"):
            return httpx.Response(200, json={"data": [
                {"name": "reach", "values": [{"value": 300}]}, {"name": "saved", "values": [{"value": 7}]},
                {"name": "views", "total_value": {"value": 450}}]})
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"data": [
                {"id": "m1", "caption": "c", "timestamp": "2026-09-30T10:00:00+0000", "permalink": "p"},
                {"id": "s1", "timestamp": "2026-09-30T11:00:00+0000", "media_product_type": "STORY"}]})
        return httpx.Response(200, json={"like_count": 40, "comments_count": 6})

    _mock(monkeypatch, instagram, "build_client", ig)
    adapter = instagram.InstagramAdapter({"ig_user_id": "9", "access_token": "EAAtoken"})
    m = await adapter.fetch_metrics("m1")
    assert (m.likes, m.replies, m.views, m.saves, m.extra["reach"], m.missing) == (40, 6, 450, 7, 300, None)
    assert [p.external_id for p in await adapter.list_recent(datetime(2026, 9, 20))] == ["m1"]

    def th(request):
        if request.url.path.endswith("/insights"):
            return httpx.Response(403, json={"error": {"code": 10, "message": "needs threads_manage_insights"}})
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"data": [
                {"id": "t1", "text": "a", "timestamp": "2026-09-30T10:00:00+0000"},
                {"id": "t2", "media_type": "REPOST_FACADE", "timestamp": "2026-09-30T10:00:00+0000"},
                {"id": "t3", "is_reply": True, "timestamp": "2026-09-30T10:00:00+0000"}]})
        return httpx.Response(200, json={"id": "t1"})

    _mock(monkeypatch, threads, "build_client", th)
    adapter = threads.ThreadsAdapter({"access_token": "tok"})
    m = await adapter.fetch_metrics("t1")
    assert m.likes is None and "threads_manage_insights" in m.missing
    assert [p.external_id for p in await adapter.list_recent(datetime(2026, 9, 20))] == ["t1"]


async def test_reddit_score_comments_and_a_removed_submission(monkeypatch):
    class Fake:
        def __init__(self):
            self.closed = 0

        async def submission(self, id):
            if id == "gone":
                return SimpleNamespace(removed_by_category="deleted", author=None)
            return SimpleNamespace(removed_by_category=None, author="me", score=31, num_comments=8, upvote_ratio=0.94)

        async def close(self):
            self.closed += 1

    fake = Fake()
    adapter = reddit.RedditAdapter({"client_id": "a", "client_secret": "b", "username": "c", "password": "d"})
    monkeypatch.setattr(adapter, "_reddit", lambda: fake)
    m = await adapter.fetch_metrics("t3_abc")
    assert (m.likes, m.replies, m.extra["upvote_ratio"]) == (31, 8, 0.94)
    with pytest.raises(PostGone):
        await adapter.fetch_metrics("gone")
    assert fake.closed == 2


# --- The service ------------------------------------------------------------------


class FakeAdapter:
    def __init__(self):
        self.numbers: dict[str, Metrics] = {}
        self.gone: set[str] = set()
        self.refuse: dict[str, str] = {}
        self.listing: list[RemotePost] = []
        self.asked: list[str] = []

    async def fetch_metrics(self, external_id):
        self.asked.append(external_id)
        if external_id in self.gone:
            raise PostGone(external_id)
        if external_id in self.refuse:
            raise PlatformError(self.refuse[external_id])
        return self.numbers.get(external_id, Metrics(likes=1))

    async def list_recent(self, since):
        return [p for p in self.listing if p.posted_at is None or p.posted_at >= since]


@pytest.fixture
def fake(monkeypatch):
    adapter = FakeAdapter()

    async def get(self, platform):
        return adapter if platform == "bluesky" else None

    monkeypatch.setattr(eng._Adapters, "get", get)
    return adapter


async def _published(session, external_id, posted_at, **fields) -> PublishedPost:
    row = PublishedPost(platform="bluesky", external_id=external_id, posted_at=posted_at, text_sent=f"text {external_id}", **fields)
    session.add(row)
    await session.commit()
    return row


async def _readings(session, row_id):
    await session.rollback()
    return list((await session.execute(
        select(EngagementSnapshot).where(EngagementSnapshot.published_post_id == row_id).order_by(EngagementSnapshot.id)
    )).scalars())


async def test_a_pass_reads_what_is_due_and_plans_the_rest(session, fake):
    now = utcnow()
    due = await _published(session, "at://due", now - 2 * DAY)
    soon = await _published(session, "at://soon", now - 0.5 * DAY)
    dry = await _published(session, "dryrun-abc", now - 2 * DAY)
    due_id, soon_id, dry_id, soon_at = due.id, soon.id, dry.id, soon.posted_at
    fake.numbers["at://due"] = Metrics(likes=7, reposts=2, views=None)

    report, later = await eng.daily(now=now)
    assert report.taken == 1
    (reading,) = await _readings(session, due_id)
    assert (reading.checkpoint, reading.likes, reading.reposts, reading.views) == (1, 7, 2, None)
    assert reading.interactions == 9
    assert await _readings(session, dry_id) == [], "a dry run went nowhere, so there is nothing to read"
    planned = dict(later)
    # The column keeps whole seconds, rounded.
    assert abs(planned[soon_id] - (soon_at + DAY)) <= timedelta(seconds=1)

    # Read again the same day: nothing new.
    report, _ = await eng.daily(now=now)
    assert report.taken == 0


async def test_a_post_made_by_hand_is_added_and_the_apps_own_are_not(session, fake):
    now = utcnow()
    await _published(session, "at://ours", now - 3 * DAY)
    fake.listing = [
        RemotePost("at://ours", now - 3 * DAY, "ours"),
        RemotePost("at://by-hand", now - 2 * DAY, "I typed this in the app", "https://bsky.app/x"),
    ]
    report, _ = await eng.daily(now=now)
    assert report.imported == 1
    await session.rollback()
    rows = {r.external_id: r for r in (await session.execute(select(PublishedPost))).scalars()}
    assert rows["at://by-hand"].origin == "manual" and rows["at://by-hand"].post_id is None
    assert rows["at://by-hand"].text_sent == "I typed this in the app"
    assert rows["at://ours"].origin == "system"
    report, _ = await eng.daily(now=now)
    assert report.imported == 0, "found once, kept once"


async def test_removed_only_after_the_platform_says_gone_on_two_days(session, fake):
    now = utcnow()
    row = await _published(session, "at://deleted", now - 3 * DAY)
    missing = await _published(session, "at://just-missing", now - 3 * DAY)
    row_id, missing_id = row.id, missing.id
    fake.gone.add("at://deleted")
    fake.listing = []  # neither is in the listing

    await eng.daily(now=now)
    await session.rollback()
    first = await session.get(PublishedPost, row_id, populate_existing=True)
    assert first.status == "live" and first.extra["gone_seen_at"]
    await eng.daily(now=now + timedelta(hours=6))
    await session.rollback()
    assert (await session.get(PublishedPost, row_id, populate_existing=True)).status == "live", "too soon to be sure"

    await eng.daily(now=now + DAY)
    await session.rollback()
    gone = await session.get(PublishedPost, row_id, populate_existing=True)
    assert gone.status == "removed" and gone.extra["removed_at"]
    kept = await session.get(PublishedPost, missing_id, populate_existing=True)
    assert kept.status == "live", "missing from a listing alone is never a deletion"


async def test_a_listing_that_names_a_post_twice_does_not_end_the_pass(session, fake):
    """Regression: the second insert of the same id hit the unique key, the
    rollback expired every loaded row, and reading one after it raised --
    ending the daily pass before its status and its next readings' jobs."""
    now = utcnow()
    # Old enough to be listed, too young for a reading: only matching asks.
    gone = await _published(session, "at://ours-deleted", now - timedelta(hours=3))
    gone_id = gone.id
    fake.gone.add("at://ours-deleted")
    twice = RemotePost("at://by-hand", now - 2 * DAY, "typed twice in a paged listing")
    fake.listing = [twice, twice]

    report, _ = await eng.daily(now=now)
    assert report.imported == 1 and report.gone == 1
    await session.rollback()
    row = await session.get(PublishedPost, gone_id, populate_existing=True)
    assert row.extra["gone_seen_at"], "the post missing from the listing was still asked about"


async def test_a_reading_whose_note_cannot_be_saved_does_not_end_the_pass(session, fake, monkeypatch):
    now = utcnow()
    first = await _published(session, "at://a", now - 2 * DAY)
    second = await _published(session, "at://b", now - 2 * DAY)
    first_id, second_id = first.id, second.id
    fake.refuse["at://a"] = "Meta refused this one"
    real = eng._note_failure

    async def note_then_fail(session, row, report, message, now):
        await real(session, row, report, message, now)
        raise RuntimeError("the database went away for a moment")

    monkeypatch.setattr(eng, "_note_failure", note_then_fail)
    report, _ = await eng.daily(now=now)
    assert report.taken == 1
    assert len(await _readings(session, second_id)) == 1, "the next post was still read"
    assert await _readings(session, first_id) == []


async def test_a_missing_permission_is_recorded_for_the_page(session, fake):
    now = utcnow()
    await _published(session, "at://p", now - 2 * DAY)
    fake.numbers["at://p"] = Metrics(likes=None, missing="all numbers need threads_manage_insights")
    await eng.daily(now=now)
    await session.rollback()
    status = await eng.platform_status(session)
    assert "threads_manage_insights" in status["bluesky"]["missing"]
    assert status["bluesky"]["matched_at"]


async def test_one_post_meta_refuses_is_marked_on_it_not_blamed_on_the_token(session, fake):
    """Seen live: three Facebook posts of 47 answered code 10, and the page said
    the token was rejected while the rest read fine."""
    now = utcnow()
    good = await _published(session, "at://ok", now - 2 * DAY)
    odd = await _published(session, "at://odd", now - 2 * DAY)
    good_id, odd_id = good.id, odd.id
    fake.refuse["at://odd"] = "(#10) Object does not exist, cannot be loaded due to missing permission"
    report = await eng.refresh(session, now=now)
    assert report.taken == 1 and report.failed_by == {"bluesky": 1}
    await session.rollback()
    status = (await eng.platform_status(session))["bluesky"]
    assert status["error"].startswith("1 post could not be read (the others were)")
    odd = await session.get(PublishedPost, odd_id, populate_existing=True)
    assert "(#10)" in odd.extra["read_error"]
    assert not ((await session.get(PublishedPost, good_id)).extra or {}).get("read_error")

    # It reads next time: the post's note goes, and so does the warning.
    fake.refuse.clear()
    await eng.refresh(session, now=now)
    await session.rollback()
    odd = await session.get(PublishedPost, odd_id, populate_existing=True)
    assert "read_error" not in (odd.extra or {})
    assert "error" not in (await eng.platform_status(session))["bluesky"]

    # The only post read this time turns out deleted: that is an answer too,
    # so the warning from before does not linger.
    fake.refuse["at://odd"] = "(#10) refused"
    await eng.refresh(session, now=now)
    fake.refuse.clear()
    fake.gone = {"at://ok", "at://odd"}
    await eng.refresh(session, now=now)
    await session.rollback()
    assert "error" not in (await eng.platform_status(session))["bluesky"]
    fake.gone = set()

    # Nothing on the account reads: that is the token, and says so plainly.
    fake.refuse.update({"at://ok": "token expired", "at://odd": "token expired"})
    await eng.refresh(session, now=now)
    await session.rollback()
    assert (await eng.platform_status(session))["bluesky"]["error"] == "token expired"


async def test_refresh_reads_everything_recent_as_a_refresh(session, fake):
    now = utcnow()
    recent = await _published(session, "at://r", now - 3 * DAY)
    await _published(session, "at://old", now - 60 * DAY)
    recent_id = recent.id
    report = await eng.refresh(session, now=now)
    assert report.taken == 1
    assert [r.checkpoint for r in await _readings(session, recent_id)] == [eng.REFRESH]


# --- The pages ---------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main, security

    async def noop():
        return None

    monkeypatch.setattr(main.scheduler_service, "start", noop)
    monkeypatch.setattr(main.scheduler_service, "stop", noop)
    monkeypatch.setattr(main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://testserver", follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_the_results_page_shows_numbers_history_and_filters(client, session, monkeypatch):
    now = utcnow()
    best = await _published(session, "at://best", now - 6 * DAY, quote_text="The best quote")
    hand = await _published(session, "at://hand", now - 2 * DAY, origin="manual",
                            extra={"read_error": "(#10) refused", "read_error_at": now.isoformat()})
    for checkpoint, likes in ((1, 3), (7, 40)):
        session.add(EngagementSnapshot(published_post_id=best.id, platform="bluesky", checkpoint=checkpoint,
                                       fetched_at=best.posted_at + checkpoint * DAY, likes=likes, reposts=5))
    session.add(EngagementSnapshot(published_post_id=hand.id, platform="bluesky", checkpoint=1,
                                   fetched_at=now, likes=2))
    await session.commit()

    html = (await client.get("/results", params={"sort": "likes"})).text
    assert html.index("text at://best") < html.index("text at://hand"), "most likes first"
    assert ">40<" in html and "day 7" in html and "by hand" in html
    assert "could not be read" in html and "(#10) refused" in html

    from hub.posting.services import settings_service
    from hub.posting.services.platforms.bluesky import BlueskyAdapter

    monkeypatch.setattr(BlueskyAdapter, "has_credentials", lambda self: True)
    await settings_service._write(session, eng.STATUS_KEY, {"bluesky": {
        "error": "token expired", "error_at": now.isoformat(), "checked_at": now.isoformat()}})
    await session.commit()
    html = (await client.get("/results")).text
    assert "token expired" in html and "(seen " in html and "last read" in html
    only_hand = (await client.get("/results", params={"origin": "manual"})).text
    assert "text at://hand" in only_hand and "text at://best" not in only_hand

    dashboard = (await client.get("/")).text
    assert 'id="best"' in dashboard and "text at://best" in dashboard


async def test_refresh_now_queues_a_background_read(client, monkeypatch):
    from hub.posting.services.scheduler_service import scheduler_service

    added = []
    monkeypatch.setattr(scheduler_service.scheduler, "add_job", lambda fn, *a, **k: added.append(k.get("id")))
    response = await client.post("/results/refresh")
    assert response.status_code == 303 and added == ["engagement-refresh"]


async def test_the_curator_is_given_every_reading(engine, session, monkeypatch):
    from hub.posting import main
    from hub.posting.config import settings

    monkeypatch.setattr(settings, "curator_api_token", "tok")
    post = ScheduledPost(source="news_curator", content_type="news_link", platforms={"bluesky": {}},
                         scheduled_time=utcnow(), status="posted", external_ref="k1", custom_text="x")
    session.add(post)
    await session.commit()
    row = await _published(session, "at://c", utcnow() - 8 * DAY, post_id=post.id)
    session.add(EngagementSnapshot(published_post_id=row.id, platform="bluesky", checkpoint=7,
                                   fetched_at=utcnow(), likes=11, views=None))
    await session.commit()

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://testserver") as c:
        answer = (await c.get("/api/curator/posts", params={"ids": str(post.id)},
                              headers={"Authorization": "Bearer tok"})).json()
    entry = answer["posts"][0]["platforms"]["bluesky"]
    assert entry["live"] is True
    assert entry["engagement"][0]["likes"] == 11 and entry["engagement"][0]["checkpoint"] == 7
    assert json.dumps(answer)


async def test_the_daily_pass_registers_the_readings_due_before_the_next(monkeypatch):
    from hub.posting.services.scheduler_service import (
        METRICS_JOB_PREFIX,
        SchedulerService,
    )

    when = utcnow() + timedelta(hours=5)

    async def daily():
        return eng.RunReport(), [(41, when)]

    monkeypatch.setattr(eng, "daily", daily)
    service = SchedulerService()
    await service._engagement_pass()
    job = service.scheduler.get_job(f"{METRICS_JOB_PREFIX}41")
    assert job is not None and tuple(job.args) == (41,)
    assert 41 not in service.registered_post_ids(), "a reading is not a post"


async def test_the_insights_check_prints_meta_s_own_answer(monkeypatch, capsys):
    """scripts/check_insights.py: the raw reply behind the Results page's summary,
    with no token printed."""
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "check_insights", Path(__file__).resolve().parents[2] / "scripts" / "posting" / "check_insights.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def handler(request):
        if request.url.path == "/debug_token":
            return httpx.Response(200, json={"data": {"type": "USER", "scopes": ["read_insights"]}})
        if request.url.path.endswith("/insights"):
            return httpx.Response(400, json={"error": {"code": 190, "message": "(#190) needs a Page token"}})
        return httpx.Response(200, json={"reactions": {"summary": {"total_count": 2}}})

    _mock(monkeypatch, facebook, "build_client", handler)

    async def creds(session, platform):
        return {"page_id": "111", "page_access_token": "SECRET-TOKEN"}

    async def latest(session, platform):
        return "111_222"

    monkeypatch.setattr(script.registry, "load_credentials", creds)
    monkeypatch.setattr(script, "_latest", latest)
    await script.check("facebook", None)
    out = capsys.readouterr().out
    assert '"type": "USER"' in out and "needs a Page token" in out
    assert "SECRET-TOKEN" not in out


# --- A thread is one row but several posts -------------------------------------------------


def _thread_extra(ids, planned=None, **more):
    planned = planned or len(ids)
    return {
        "thread": {"sent": len(ids), "total": planned, "ids": ids, "error": None},
        "response": {"thread": {"posts": [f"post {i}" for i in range(planned)], "ids": ids[:1]}},
        **more,
    }


async def _read_once(session, row, now):
    row_id = row.id
    report, _ = await eng.daily(now=now)
    return report, await _readings(session, row_id)


async def test_a_thread_reading_adds_up_every_post_and_keeps_the_first_posts_own_numbers(session, fake):
    now = utcnow()
    row = await _published(session, "at://t1", now - 2 * DAY, extra=_thread_extra(["at://t1", "at://t2", "at://t3"]))
    fake.numbers.update({
        "at://t1": Metrics(likes=10, reposts=2, replies=3),
        "at://t2": Metrics(likes=4, reposts=1, replies=2),
        "at://t3": Metrics(likes=1, reposts=None, replies=0),
    })
    report, (reading,) = await _read_once(session, row, now)
    assert fake.asked[:3] == ["at://t1", "at://t2", "at://t3"]
    # Replies: each post but the last has the author's own next post under it.
    assert (reading.likes, reading.reposts, reading.replies, reading.views) == (15, 3, 3, None)
    assert reading.extra["head"] == {"likes": 10, "reposts": 2, "replies": 2, "quotes": None, "views": None, "saves": None}
    assert (reading.extra["thread_posts"], reading.extra["thread_read"], reading.extra["own_replies"]) == (3, "3 of 3", 2)
    assert report.taken == 1


async def test_a_later_post_that_fails_or_is_gone_never_costs_the_first_posts_reading(session, fake):
    now = utcnow()
    row = await _published(session, "at://t1", now - 2 * DAY, extra=_thread_extra(["at://t1", "at://t2", "at://t3"]))
    fake.numbers["at://t1"] = Metrics(likes=10, replies=1)
    fake.gone.add("at://t2")
    fake.refuse["at://t3"] = "temporarily unavailable"
    row_id = row.id
    report, (reading,) = await _read_once(session, row, now)
    assert (reading.likes, reading.replies, reading.extra["thread_read"]) == (10, 0, "1 of 3")
    assert report.taken == 1 and not report.failed_by
    await session.rollback()
    assert "read_error" not in ((await session.get(PublishedPost, row_id)).extra or {})


async def test_a_failed_first_post_is_a_failed_reading_and_later_posts_are_not_even_asked(session, fake):
    now = utcnow()
    row = await _published(session, "at://t1", now - 2 * DAY, extra=_thread_extra(["at://t1", "at://t2"]))
    fake.refuse["at://t1"] = "refused"
    report, readings = await _read_once(session, row, now)
    assert readings == [] and report.failed_by == {"bluesky": 1}
    assert "at://t2" not in fake.asked                              # the rest of the thread is never asked about


async def test_a_thread_that_stopped_part_way_reads_only_the_posts_that_went_out(session, fake):
    now = utcnow()
    row = await _published(session, "at://t1", now - 2 * DAY, extra=_thread_extra(["at://t1", "at://t2"], planned=4))
    fake.numbers.update({"at://t1": Metrics(likes=5, replies=2), "at://t2": Metrics(likes=2, replies=0)})
    _, (reading,) = await _read_once(session, row, now)
    assert fake.asked[:2] == ["at://t1", "at://t2"] and "at://t3" not in fake.asked
    assert (reading.likes, reading.replies, reading.extra["thread_posts"]) == (7, 1, 2)    # only post one has a follow-up


async def test_the_number_of_posts_read_in_one_reading_is_capped(session, fake, monkeypatch):
    monkeypatch.setattr(eng, "MAX_THREAD_READS", 3)
    now = utcnow()
    ids = [f"at://t{i}" for i in range(6)]
    row = await _published(session, ids[0], now - 2 * DAY, extra=_thread_extra(ids))
    _, (reading,) = await _read_once(session, row, now)
    assert fake.asked[:3] == ids[:3] and not set(ids[3:]) & set(fake.asked)
    assert reading.extra["thread_read"] == "3 of 6"


async def test_an_ordinary_post_is_read_exactly_as_before(session, fake):
    now = utcnow()
    row = await _published(session, "at://plain", now - 2 * DAY)
    fake.numbers["at://plain"] = Metrics(likes=7, replies=3)
    _, (reading,) = await _read_once(session, row, now)
    assert (reading.likes, reading.replies, reading.extra) == (7, 3, None)


async def test_the_link_comment_the_app_posted_is_not_counted_as_a_reply(session, fake):
    now = utcnow()
    posted = await _published(session, "at://a", now - 2 * DAY, extra={"link_comment": "ok: abc"})
    failed = await _published(session, "at://b", now - 2 * DAY, extra={"link_comment": "failed: nope"})
    fake.numbers.update({"at://a": Metrics(likes=1, replies=3), "at://b": Metrics(likes=1, replies=3)})
    posted_id, failed_id = posted.id, failed.id
    await eng.daily(now=now)
    (a,) = await _readings(session, posted_id)
    a_seen = (a.replies, a.extra)              # read now: the next _readings() rolls back and expires it
    (b,) = await _readings(session, failed_id)
    assert (a_seen[0], a_seen[1]["own_replies"]) == (2, 1)
    assert (b.replies, b.extra) == (3, None)


def test_own_replies_are_one_per_post_with_a_follow_up_plus_a_posted_link_comment():
    assert eng.own_replies(None, index=0, count=1) == 0
    assert eng.own_replies(None, index=0, count=3) == 1 and eng.own_replies(None, index=2, count=3) == 0
    assert eng.own_replies({"link_comment": "ok: 1"}, index=0, count=1) == 1
    assert eng.own_replies({"link_comment": "ok: 1"}, index=1, count=3) == 1      # the comment is under the first post only
    assert eng.own_replies({"link_comment": "failed: x"}, index=0, count=1) == 0
