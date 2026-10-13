"""The Analytics page: the maths, the filters, and the pages the cards open."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.models import (
    AccountSnapshot,
    EngagementSnapshot,
    PostLog,
    PublishedPost,
    ScheduledPost,
)
from services import engagement_service as eng
from services import metrics_service as ms
from services import post_insights as pi
from services.platforms import bluesky, facebook, instagram, mastodon, threads
from services.platforms.base import PlatformError

# A fixed Monday noon in New York (UTC-4): nothing here reads the real clock.
NOW = datetime(2026, 6, 15, 16, 0)
DAY = timedelta(days=1)


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def _post(session, n, when, *, platform="bluesky", likes=None, views=None, text=None, kind="quote", images=0, field="Philosophy", reach=None):
    row = PublishedPost(
        platform=platform, external_id=f"id-{n}", posted_at=when, scheduled_time=when, origin="system", status="live",
        content_type=kind, text_sent=text or f"post number {n}", quote_text=text, author_field=field, image_count=images,
    )
    session.add(row)
    await session.flush()
    if likes is not None:
        session.add(EngagementSnapshot(
            published_post_id=row.id, platform=platform, checkpoint=1, fetched_at=when + DAY,
            likes=likes, views=views, extra={"reach": reach} if reach is not None else None,
        ))
    await session.commit()
    return row


def _filters(**kw):
    return ms.parse_filters(**kw)


# --- NLP ----------------------------------------------------------------------------------


def test_sentiment_is_signed_and_labelled():
    assert pi.sentiment_label(pi.sentiment("I love this wonderful, great day")) == "positive"
    assert pi.sentiment_label(pi.sentiment("This is awful, terrible and I hate it")) == "negative"
    assert pi.sentiment_label(pi.sentiment("")) == "neutral"


def test_words_drop_links_names_stopwords_and_hashtags():
    found = pi.words("Check https://x.com/a @bob the Courage of the brave #quote")
    assert found == ["check", "courage", "brave"]


def test_word_cloud_counts_a_word_once_per_post_and_skips_one_off_words():
    cloud = pi.word_cloud([("courage courage wins", 0.5), ("courage fades", -0.5), ("lonely", 0.0)])
    assert [w["word"] for w in cloud] == ["courage"]
    assert cloud[0]["count"] == 2 and cloud[0]["sentiment"] == 0.0


def test_reasons_need_a_big_enough_group_and_are_capped_at_three():
    def feats(**v):
        return pi.Features(values=v, sentiment=0.0)

    winners = [(feats(has_image="with a photo", length="short", hashtags="no hashtags", time_band="morning", weekday="Monday"), 3.0)] * 3
    losers = [(feats(has_image="text only", length="long", hashtags="3 or more hashtags", time_band="night", weekday="Friday"), 0.5)] * 6
    table = pi.groups(winners + losers)
    out = pi.reasons(winners[0][0], table)
    assert len(out) == 3
    assert out == pi.reasons(winners[0][0], table)  # deterministic
    # Two posts are not a pattern: a group of two is never offered.
    thin = pi.groups([(feats(has_image="with a photo"), 9.0)] * 2 + [(feats(has_image="text only"), 1.0)] * 6)
    assert pi.reasons(feats(has_image="with a photo"), thin) == []


# --- Series, NULLs, spikes, times ------------------------------------------------------------


async def test_series_sums_by_local_day_and_keeps_unreported_numbers_null(session):
    await _post(session, 1, NOW - DAY, platform="bluesky", likes=4)
    await _post(session, 2, NOW - DAY, platform="facebook", likes=10, views=500, reach=300)
    rows = await ms.load_posts(session, _filters(), NOW - 10 * DAY, NOW)
    ms.score_posts(rows)
    out = ms.series(rows)
    assert out["all"][0]["interactions"] == 14
    assert out["all"][0]["views"] == 500          # only Facebook reports views
    assert out["bluesky"][0]["views"] is None      # not 0
    assert out["facebook"][0]["reach"] == 300


async def test_an_unread_post_has_no_numbers_not_zero(session):
    await _post(session, 1, NOW - DAY, likes=None)
    rows = await ms.load_posts(session, _filters(), NOW - 10 * DAY, NOW)
    assert rows[0].interactions is None and rows[0].read is False
    assert ms.series(rows)["all"][0]["interactions"] is None


def test_a_spike_stands_out_and_a_flat_series_has_none():
    flat = [{"date": f"2026-06-{d:02d}", "posts": 1, "likes": 10} for d in range(1, 12)]
    assert ms.detect_spikes(flat, "likes") == []
    spiked = [dict(p) for p in flat]
    spiked[5]["likes"] = 400
    found = ms.detect_spikes(spiked, "likes")
    assert [s["date"] for s in found] == ["2026-06-06"]
    assert ms.detect_spikes(spiked[:5], "likes") == []   # too few days to say


async def test_best_times_use_local_time_and_never_call_a_thin_cell_best(session):
    # 14:00 UTC is 10:00 in New York in June (UTC-4).
    for n in range(3):
        await _post(session, n, datetime(2026, 6, 1 + n * 7, 14, 0), likes=20)
    await _post(session, 9, datetime(2026, 6, 3, 22, 0), likes=2)
    await _post(session, 10, datetime(2026, 6, 4, 22, 0), likes=1)
    rows = await ms.load_posts(session, _filters(), NOW - 30 * DAY, NOW)
    ms.score_posts(rows)
    times = ms.best_times(rows)
    top = times["top"][0]
    assert (top["weekday"], top["hour"], top["posts"]) == (0, 10, 3)
    assert not any(c["thin"] for c in times["top"])
    assert any(c["thin"] for c in times["cells"])


async def test_the_best_time_follows_the_clock_change(session):
    # Same 10:00 New York slot either side of the November fall-back.
    await _post(session, 1, datetime(2026, 10, 26, 14, 0), likes=5)   # EDT, UTC-4
    await _post(session, 2, datetime(2026, 11, 2, 15, 0), likes=5)    # EST, UTC-5
    rows = await ms.load_posts(session, _filters(days="365"), datetime(2026, 10, 1), datetime(2026, 12, 1))
    assert {(r.local.weekday(), r.local.hour) for r in rows} == {(0, 10)}


async def test_score_compares_a_post_with_its_own_platforms_usual(session):
    for n in range(4):
        await _post(session, n, NOW - (n + 1) * DAY, platform="facebook", likes=100)
    await _post(session, 10, NOW - DAY, platform="bluesky", likes=2)
    await _post(session, 11, NOW - 2 * DAY, platform="bluesky", likes=2)
    await _post(session, 12, NOW - 3 * DAY, platform="bluesky", likes=8)
    rows = await ms.load_posts(session, _filters(), NOW - 10 * DAY, NOW)
    ms.score_posts(rows)
    scores = {r.id: r.score for r in rows}
    best = max(scores, key=scores.get)
    assert next(r for r in rows if r.id == best).platform == "bluesky"   # 8 vs usual 2, not 100


# --- The dashboard -------------------------------------------------------------------------------


async def test_dashboard_filters_and_compares_with_the_period_before(session):
    for n in range(4):
        await _post(session, n, NOW - (n + 1) * DAY, platform="bluesky", likes=10, kind="quote", field="Business")
    await _post(session, 20, NOW - 5 * DAY, platform="threads", likes=30, kind="custom_text", field="")
    for n in range(2):
        await _post(session, 30 + n, NOW - (10 + n) * DAY, platform="bluesky", likes=10)
    data = await ms.dashboard(session, _filters(days="7"), now=NOW)
    assert data["kpis"]["current"]["posts"] == 5
    assert data["kpis"]["current"]["interactions"] == 70
    assert data["kpis"]["previous"]["posts"] == 2
    assert data["kpis"]["change"]["posts"] == 1.5
    only = await ms.dashboard(session, _filters(days="7", platform="threads"), now=NOW)
    assert only["kpis"]["current"]["posts"] == 1
    kind = await ms.dashboard(session, _filters(days="7", kind="custom_text"), now=NOW)
    assert kind["kpis"]["current"]["posts"] == 1
    bad = await ms.dashboard(session, _filters(days="7", platform="nope"), now=NOW)
    assert bad["kpis"]["current"]["posts"] == 5     # an unknown platform is dropped, not an error


async def test_a_cross_filter_narrows_other_widgets_but_not_its_own(session):
    await _post(session, 1, datetime(2026, 6, 10, 14, 0), likes=20, text="I love this wonderful great day")
    await _post(session, 2, datetime(2026, 6, 11, 14, 0), likes=2, text="This is awful and terrible, I hate it")
    everything = await ms.dashboard(session, _filters(days="30"), now=NOW)
    assert everything["sentiment"]["counts"] == {"positive": 1, "negative": 1}
    positive = await ms.dashboard(session, _filters(days="30", sentiment="positive"), now=NOW)
    assert positive["kpis"]["current"]["posts"] == 1             # the rest follow the click
    assert positive["sentiment"]["counts"] == {"positive": 1, "negative": 1}   # the donut keeps its slices
    cell = await ms.dashboard(session, _filters(days="30", weekday="2", hour="10"), now=NOW)
    assert cell["kpis"]["current"]["posts"] == 1
    assert len(cell["times"]["cells"]) == 2                        # the heatmap still shows every cell


async def test_posts_drilldown_returns_reasons_and_respects_the_post_filter(session):
    for n in range(8):
        await _post(session, n, NOW - (n + 1) * DAY, likes=40 if n < 4 else 2, images=1 if n < 4 else 0, text=f"wonderful day {n}")
    rows = await ms.posts(session, _filters(days="30"), now=NOW)
    assert rows[0]["score"] >= rows[-1]["score"]
    assert rows[0]["reasons"] and len(rows[0]["reasons"]) <= 3
    one = await ms.posts(session, _filters(days="30", post=str(rows[0]["id"])), now=NOW)
    assert [r["id"] for r in one] == [rows[0]["id"]]


async def test_failure_rate_counts_failed_and_partial_against_all_finished(session):
    for status in ("posted", "posted", "failed", "partial"):
        session.add(ScheduledPost(source="manual", content_type="custom_text", custom_text="x", platforms={"bluesky": {}}, scheduled_time=NOW - DAY, status=status))
    session.add(ScheduledPost(source="manual", content_type="custom_text", custom_text="x", platforms={"bluesky": {}}, scheduled_time=NOW - DAY, status="skipped"))
    await session.commit()
    failed, finished = await ms.failure_counts(session, _filters(), NOW - 7 * DAY, NOW)
    assert (failed, finished) == (2, 4)


# --- Followers -----------------------------------------------------------------------------------


class _Followers:
    def __init__(self, count=None, error=None):
        self.count, self.error = count, error

    async def fetch_followers(self):
        if self.error:
            raise self.error
        return self.count


class _Adapters:
    def __init__(self, by):
        self.by = by

    async def get(self, platform):
        return self.by.get(platform)


async def test_followers_are_stored_once_a_day_and_one_failure_stops_nobody(session):
    adapters = _Adapters({"bluesky": _Followers(error=PlatformError("down")), "mastodon": _Followers(count=77)})
    report = eng.RunReport()
    await eng.record_followers(session, adapters, report, now=NOW)
    await eng.record_followers(session, _Adapters({"mastodon": _Followers(count=80)}), eng.RunReport(), now=NOW + timedelta(hours=3))
    await session.rollback()
    rows = (await session.execute(select(AccountSnapshot))).scalars().all()
    assert [(r.platform, r.followers) for r in rows] == [("mastodon", 80)]    # same day replaced, not doubled
    assert "bluesky" in report.follower_errors and report.followers == {"mastodon": 77}


async def test_follower_series_carries_a_platform_forward_into_the_total(session):
    for platform, day, n in (("bluesky", date(2026, 6, 10), 100), ("mastodon", date(2026, 6, 11), 50), ("bluesky", date(2026, 6, 12), 110)):
        session.add(AccountSnapshot(platform=platform, day=day, taken_at=datetime.combine(day, datetime.min.time()), followers=n))
    await session.commit()
    out = await ms.follower_series(session, _filters(), NOW - 10 * DAY, NOW)
    assert [p["followers"] for p in out["all"]] == [100, 150, 160]


# --- Routes ----------------------------------------------------------------------------------------


async def test_the_pages_need_the_login(client):
    from app import main as app_main

    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(transport=transport, base_url="http://testserver", follow_redirects=False) as anon:
        for path in ("/metrics", "/metrics/top", "/metrics/failures"):
            assert (await anon.get(path, headers={"Accept": "text/html"})).status_code in (302, 303, 307), path
        assert (await anon.get("/api/metrics/dashboard")).status_code == 401
        assert (await anon.get("/api/metrics/posts.csv")).status_code == 401


async def test_dashboard_api_survives_hostile_query_values(client):
    junk = "days=%C2%B2&start=9999-12-31&end=1&weekday=99&hour=-1&day=nope&post=%C2%B2&platform=,,x&compare=zzz&sentiment=<script>"
    response = await client.get(f"/api/metrics/dashboard?{junk}&granularity=bogus&metric=bogus")
    assert response.status_code == 200
    assert response.json()["metric"] == "interactions"
    assert (await client.get("/api/metrics/posts?days=99999999999")).status_code == 200


async def test_csv_neutralises_formulas_in_post_text(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    await _post(session, 1, now - timedelta(hours=30), likes=3, text='=HYPERLINK("http://evil","x")')
    body = (await client.get("/api/metrics/posts.csv?days=7")).text
    assert "'=HYPERLINK" in body
    assert "\n=HYPERLINK" not in body and ',=HYPERLINK' not in body


async def test_top_page_lists_posts_with_reasons_and_failures_page_lists_failures(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    for n in range(6):
        await _post(session, n, now - (n + 1) * DAY, likes=50 if n < 3 else 1, images=1 if n < 3 else 0, text=f"top candidate {n}")
    html = (await client.get("/metrics/top?days=30")).text
    assert "top candidate" in html and "Why it probably did well" in html
    bad = ScheduledPost(source="manual", content_type="custom_text", custom_text="this one broke", platforms={"threads": {}}, scheduled_time=now - DAY, status="failed")
    skipped = ScheduledPost(source="manual", content_type="custom_text", custom_text="skipped one", platforms={"threads": {}}, scheduled_time=now - DAY, status="skipped")
    session.add_all([bad, skipped])
    await session.flush()
    session.add(PostLog(post_id=bad.id, platform="threads", status="rate_limited", http_status_code=429, error_message="slow down", attempt_number=1))
    await session.commit()
    page = (await client.get("/metrics/failures?days=30")).text
    assert "this one broke" in page and "slow down" in page and "skipped one" not in page
    assert "this one broke" not in (await client.get("/metrics/failures?days=30&platform=bluesky")).text


async def test_a_platform_that_succeeded_on_retry_is_not_listed_as_failed(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    post = ScheduledPost(source="manual", content_type="custom_text", custom_text="eventually fine", platforms={"threads": {}}, scheduled_time=now - DAY, status="partial")
    session.add(post)
    await session.flush()
    session.add(PostLog(post_id=post.id, platform="threads", status="failed", error_message="blip", attempt_number=1))
    session.add(PostLog(post_id=post.id, platform="threads", status="success", attempt_number=2))
    session.add(PostLog(post_id=post.id, platform="bluesky", status="failed", error_message="still broken", attempt_number=1))
    await session.commit()
    page = (await client.get("/metrics/failures?days=30")).text
    assert "still broken" in page and "blip" not in page


async def test_dashboard_cards_link_to_their_detail_pages(client):
    html = (await client.get("/")).text
    for href in ('href="/metrics/failures?days=7"', 'href="/metrics"', 'href="/posts"', 'href="/quotes"', 'href="/results?period=7&amp;sort=newest"'):
        assert href in html, href


def test_every_adapter_that_reads_numbers_can_say_followers():
    from services.platforms import registry
    from services.platforms.base import PlatformAdapter

    for name, cls in registry.ADAPTERS.items():
        if getattr(cls, "supports_metrics", False):
            assert "fetch_followers" in cls.__dict__ or cls.fetch_followers is PlatformAdapter.fetch_followers, name



# --- Each adapter's follower count, against a fake of its API -------------------------------------


def _mock(monkeypatch, module, name, handler):
    monkeypatch.setattr(module, name, lambda *a, **k: httpx.AsyncClient(base_url="https://fake.test", transport=httpx.MockTransport(handler)))


async def test_each_adapter_reads_its_follower_count(monkeypatch):
    _mock(monkeypatch, bluesky, "build_appview_client",
          lambda r: httpx.Response(200, json={"followersCount": 1200}) if r.url.path.endswith("getProfile") and r.url.params["actor"] == "me.bsky.social" else httpx.Response(404))
    assert await bluesky.BlueskyAdapter({"handle": "@me.bsky.social", "app_password": "x"}).fetch_followers() == 1200

    _mock(monkeypatch, mastodon, "build_client",
          lambda r: httpx.Response(200, json={"followers_count": 310}) if r.url.path.endswith("verify_credentials") else httpx.Response(404))
    assert await mastodon.MastodonAdapter({"instance_url": "https://m.test", "access_token": "t"}).fetch_followers() == 310

    _mock(monkeypatch, facebook, "build_client",
          lambda r: httpx.Response(200, json={"followers_count": 905}) if r.url.path == "/111" else httpx.Response(404))
    assert await facebook.FacebookAdapter({"page_id": "111", "page_access_token": "t"}).fetch_followers() == 905

    _mock(monkeypatch, instagram, "build_client",
          lambda r: httpx.Response(200, json={"followers_count": 77}) if r.url.path == "/9" else httpx.Response(404))
    assert await instagram.InstagramAdapter({"ig_user_id": "9", "access_token": "EAAtoken"}).fetch_followers() == 77

    _mock(monkeypatch, threads, "build_client",
          lambda r: httpx.Response(200, json={"data": [{"name": "followers_count", "total_value": {"value": 2040}}]}) if r.url.path.endswith("threads_insights") else httpx.Response(404))
    assert await threads.ThreadsAdapter({"access_token": "tok"}).fetch_followers() == 2040


async def test_a_refused_follower_read_is_a_platform_error_not_a_crash(monkeypatch):
    import pytest

    _mock(monkeypatch, mastodon, "build_client", lambda r: httpx.Response(401, json={"error": "bad token"}))
    with pytest.raises(PlatformError):
        await mastodon.MastodonAdapter({"instance_url": "https://m.test", "access_token": "t"}).fetch_followers()


# --- Formats and leaderboards ----------------------------------------------------------------------


async def _tagged(session, n, when, text, *, platform="bluesky", likes=5, topic=None, kind="quote", origin="system", extra=None):
    row = PublishedPost(
        platform=platform, external_id=f"t-{n}", posted_at=when, scheduled_time=when, origin=origin, status="live",
        content_type=None if origin == "manual" else kind, text_sent=text, quote_text=text, topic=topic, extra=extra,
    )
    session.add(row)
    await session.flush()
    session.add(EngagementSnapshot(published_post_id=row.id, platform=platform, checkpoint=1, fetched_at=when + DAY, likes=likes))
    await session.commit()
    return row


async def test_formats_are_derived_and_chartable(session):
    await _tagged(session, 1, NOW - DAY, "plain quote", kind="quote", likes=2)
    await _tagged(session, 2, NOW - 2 * DAY, "a thread", kind="custom_text", likes=40, extra={"response": {"thread": {"posts": [1, 2]}}})
    await _tagged(session, 3, NOW - 3 * DAY, "found on the account", origin="manual", likes=3)
    data = await ms.dashboard(session, _filters(days="30"), now=NOW)
    labels = {f["label"] for f in data["formats"]}
    assert labels == {"Quote (text)", "Thread", "Posted outside the app"}
    only = await ms.dashboard(session, _filters(days="30", format="thread"), now=NOW)
    assert only["kpis"]["current"]["posts"] == 1
    assert len(only["formats"]) == 3             # the chart you clicked keeps its bars
    posts = await ms.posts(session, _filters(days="30", format="thread"), now=NOW)
    assert [p["format"]["key"] for p in posts] == ["thread"]
    assert "format" in data["works"]


async def test_hashtag_board_ranks_by_score_counts_once_per_post_and_sets_thin_tags_aside(session):
    for n in range(4):
        await _tagged(session, n, NOW - (n + 1) * DAY, "win #Stoic #stoic #STOIC text", likes=30)
    for n in range(4, 8):
        await _tagged(session, n, NOW - (n + 1) * DAY, "meh #habits text", likes=2)
    await _tagged(session, 20, NOW - DAY, "one off #lucky", likes=500)
    data = await ms.dashboard(session, _filters(days="30"), now=NOW)
    board = data["leaderboards"]["hashtags"]
    assert [r["label"] for r in board["ranked"]] == ["#stoic", "#habits"]
    assert board["ranked"][0]["posts"] == 4            # case-insensitive, and once per post however often typed
    assert board["ranked"][0]["score"] > board["ranked"][1]["score"]
    assert [r["label"] for r in board["thin"]] == ["#lucky"]   # one post is not a pattern


async def test_topic_board_is_threads_only_and_follows_the_platform_filter(session):
    for n in range(3):
        await _tagged(session, n, NOW - (n + 1) * DAY, "t one", platform="threads", topic="Philosophy", likes=20)
        await _tagged(session, 10 + n, NOW - (n + 1) * DAY, "b one", platform="bluesky", topic="Ignored", likes=20)
    data = await ms.dashboard(session, _filters(days="30"), now=NOW)
    topics = data["leaderboards"]["topics"]
    assert [r["label"] for r in topics["ranked"]] == ["Philosophy"]
    assert data["leaderboards"]["threads_selected"] is True
    bsky = await ms.dashboard(session, _filters(days="30", platform="bluesky"), now=NOW)
    assert bsky["leaderboards"]["threads_selected"] is False
    assert bsky["leaderboards"]["topics"]["ranked"] == []
    picked = await ms.dashboard(session, _filters(days="30", topic="philosophy"), now=NOW)
    assert picked["kpis"]["current"]["posts"] == 3
    assert [r["label"] for r in picked["leaderboards"]["topics"]["ranked"]] == ["Philosophy"]   # its own board is not narrowed


async def test_markup_in_a_post_comes_back_as_plain_data(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    await _tagged(session, 1, now - DAY, "x #<b>bold</b> #ok y", likes=3)
    (post,) = (await client.get("/api/metrics/posts?days=7")).json()["posts"]
    assert post["text"] == "x #<b>bold</b> #ok y"       # the browser sets it with textContent
    assert post["tags"] == ["#ok"]                       # a tag is word characters only


# --- Emotions -------------------------------------------------------------------------------------------


async def test_emotions_are_charted_and_filter_everything_but_themselves(session):
    for n in range(3):
        await _tagged(session, n, NOW - (n + 1) * DAY, "so happy and joyful, a delightful celebration", likes=30)
        await _tagged(session, 10 + n, NOW - (n + 1) * DAY, "heartbroken, grieving and lonely", likes=2)
    await _tagged(session, 20, NOW - DAY, "Buy now at the link", likes=4)
    data = await ms.dashboard(session, _filters(days="30"), now=NOW)
    assert data["emotions_available"] is True
    bars = {b["key"]: b for b in data["emotions"]}
    assert set(bars) == {"joy", "sadness", "neutral"}
    assert bars["joy"]["posts"] == 3 and bars["joy"]["score"] > bars["sadness"]["score"]
    assert data["emotions"][-1]["key"] == "neutral"                      # "no clear emotion" sorts last
    assert data["emotion_names"]["joy"] == "joyful"
    picked = await ms.dashboard(session, _filters(days="30", emotion="joy"), now=NOW)
    assert picked["kpis"]["current"]["posts"] == 3                         # everything else follows the click
    assert {b["key"] for b in picked["emotions"]} == {"joy", "sadness", "neutral"}   # the chart keeps its bars
    posts = await ms.posts(session, _filters(days="30", emotion="sadness"), now=NOW)
    assert len(posts) == 3 and {p["emotion"]["key"] for p in posts} == {"sadness"}
    assert "emotion" in data["works"]


async def test_an_unknown_emotion_filter_is_ignored_not_an_error(session):
    assert _filters(emotion="<script>").emotion == ""
    assert _filters(emotion="JOY").emotion == "joy"


async def test_with_the_word_list_missing_the_page_says_so_and_nothing_else_breaks(session, monkeypatch, tmp_path):
    from services import emotions

    await _tagged(session, 1, NOW - DAY, "so happy and joyful", likes=9)
    monkeypatch.setattr(emotions, "DATA", tmp_path / "gone.json")
    emotions._load.cache_clear()
    try:
        data = await ms.dashboard(session, _filters(days="30"), now=NOW)
        assert data["emotions_available"] is False
        assert data["kpis"]["current"]["posts"] == 1 and "emotion" not in data["works"]
    finally:
        monkeypatch.undo()
        emotions._load.cache_clear()


async def test_the_dashboard_api_and_csv_carry_the_emotion(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    await _tagged(session, 1, now - DAY, "so happy and joyful, a delightful celebration", likes=3)
    (post,) = (await client.get("/api/metrics/posts?days=7")).json()["posts"]
    assert post["emotion"] == {"key": "joy", "label": "joyful"} and "joy" in post["feelings"]
    assert (await client.get("/api/metrics/dashboard?days=7&emotion=joy")).json()["kpis"]["current"]["posts"] == 1
    assert (await client.get("/api/metrics/dashboard?days=7&emotion=sadness")).json()["kpis"]["current"]["posts"] == 0
    csv = (await client.get("/api/metrics/posts.csv?days=7")).text
    assert "emotion" in csv.splitlines()[0] and "joyful" in csv


# --- A thread is read as a whole -------------------------------------------------------------------------------


def _sent_thread(parts, sent=None):
    ids = [f"id-{i}" for i in range(sent or len(parts))]
    return {
        "thread": {"sent": len(ids), "total": len(parts), "ids": ids, "error": None},
        "response": {"thread": {"posts": parts, "ids": ids[:1]}},
    }


async def test_a_thread_is_one_row_read_over_all_its_posts(session):
    parts = ["A story about my week", "heartbroken, grieving and lonely #habits", "grieving and lonely again #habits"]
    row = await _tagged(session, 1, NOW - DAY, parts[0], kind="custom_text", likes=9, extra=_sent_thread(parts))
    snap = (await session.execute(select(EngagementSnapshot).where(EngagementSnapshot.published_post_id == row.id))).scalar_one()
    snap.extra = {"head": {"likes": 4, "reposts": 1, "replies": 0, "quotes": None, "views": None, "saves": None}, "thread_posts": 3}
    await session.commit()
    posts = await ms.posts(session, _filters(days="30"), now=NOW)
    assert len(posts) == 1                                           # one thread, one row
    (post,) = posts
    assert post["format"]["key"] == "thread" and post["thread_posts"] == 3
    assert all(part in post["text"] for part in parts)               # the drawer shows the whole thread
    assert post["emotion"]["key"] == "sadness"                       # the first post alone is neutral
    assert post["tags"] == ["#habits"]                               # counted once for the thread
    assert post["first_post"] == 5 and post["interactions"] == 9     # the totals, and the first post's own


async def test_a_thread_that_stopped_part_way_is_read_only_as_far_as_it_went(session):
    parts = ["so happy and joyful", "a delightful celebration", "this part never went out: heartbroken"]
    await _tagged(session, 2, NOW - DAY, parts[0], kind="custom_text", likes=3, extra=_sent_thread(parts, sent=2))
    (post,) = await ms.posts(session, _filters(days="30"), now=NOW)
    assert post["thread_posts"] == 2 and "never went out" not in post["text"] and post["emotion"]["key"] == "joy"


async def test_an_ordinary_post_has_no_thread_fields_to_show(session):
    await _tagged(session, 3, NOW - DAY, "just a post", likes=3)
    (post,) = await ms.posts(session, _filters(days="30"), now=NOW)
    assert post["thread_posts"] == 1 and post["first_post"] is None


# --- What each emotion label covers ---------------------------------------------------------------------------


async def test_each_emotion_comes_with_a_few_example_posts_and_the_words_that_earned_the_label(session):
    texts = ["delighted", "so happy and joyful, a delightful celebration", "happy day", "joyful and happy and delightful", "a joyful morning"]
    for n, text in enumerate(texts):
        await _tagged(session, n, NOW - (n + 1) * DAY, text, likes=5)
    await _tagged(session, 20, NOW - DAY, "heartbroken, grieving and lonely", likes=5)
    await _tagged(session, 21, NOW - 2 * DAY, "Buy now at the link " + "x" * 400, likes=5)
    data = await ms.dashboard(session, _filters(days="30"), now=NOW)
    examples = data["emotion_examples"]
    joy = examples["joy"]
    assert len(joy) == ms.EXAMPLES_PER_EMOTION == 3                     # a few, not all
    strengths = [e["strength"] for e in joy]
    assert strengths == sorted(strengths, reverse=True)                  # the clearest cases first
    assert all(e["words"] for e in joy) and "joyful" in " ".join(" ".join(e["words"]) for e in joy)
    assert examples["sadness"][0]["words"] and "grieving" in examples["sadness"][0]["words"]
    (neutral,) = examples["neutral"]
    assert neutral["words"] == [] and neutral["text"].endswith("...") and len(neutral["text"]) <= ms.EXAMPLE_CHARS
    # Like the chart, the examples are not narrowed by the emotion you clicked.
    picked = await ms.dashboard(session, _filters(days="30", emotion="sadness"), now=NOW)
    assert set(picked["emotion_examples"]) == set(examples)


async def test_a_post_says_which_words_gave_it_its_emotion(session):
    await _tagged(session, 1, NOW - DAY, "so happy and joyful, a delightful celebration", likes=4)
    await _tagged(session, 2, NOW - DAY, "Buy now at the link", likes=4)
    posts = {p["text"]: p for p in await ms.posts(session, _filters(days="30"), now=NOW)}
    joyful = posts["so happy and joyful, a delightful celebration"]
    assert joyful["emotion"]["key"] == "joy" and {"happy", "joyful"} <= set(joyful["emotion_words"])
    assert len(joyful["emotion_words"]) <= ms.TRIGGERS_SHOWN
    assert all(k != "joy" for k in joyful["also_feels"])               # "also" never repeats the main one
    plain = posts["Buy now at the link"]
    assert plain["emotion"]["key"] == "neutral" and plain["emotion_words"] == [] and plain["also_feels"] == []


async def test_emotion_examples_run_from_most_to_fewest_interactions_unread_last(session):
    texts = [("a delightful celebration", 5), ("so happy and joyful, a delightful celebration", 50), ("happy day, delighted", 20)]
    for n, (text, likes) in enumerate(texts):
        await _tagged(session, n, NOW - (n + 1) * DAY, text, likes=likes)
    await _post(session, 9, NOW - DAY, text="delighted and joyful", likes=None)        # never read: no number, not zero
    rows = await ms.load_posts(session, _filters(days="30"), NOW - 30 * DAY, NOW)
    ms.score_posts(rows)
    joy = ms.emotion_examples(rows, per=10)["joy"]
    assert [e["interactions"] for e in joy] == [50, 20, 5, None]
    assert all(e["words"] for e in joy)                                              # the reasons stay on every one
    assert [e["interactions"] for e in ms.emotion_examples(rows)["joy"]] == [50, 20, 5]    # only a few are shown


async def test_equal_interactions_fall_back_to_the_clearer_feeling_then_the_newer_post(session):
    await _tagged(session, 1, NOW - 3 * DAY, "happy day", likes=10)                                       # the weakest joy
    await _tagged(session, 2, NOW - 2 * DAY, "so happy and joyful, a delightful celebration", likes=10)     # the clearer joy
    await _tagged(session, 3, NOW - DAY, "so happy and joyful, a delightful celebration", likes=10)         # same, and newer
    rows = await ms.load_posts(session, _filters(days="30"), NOW - 30 * DAY, NOW)
    ms.score_posts(rows)
    ids = [e["id"] for e in ms.emotion_examples(rows)["joy"]]
    by_text = {r.id: r.text for r in rows}
    assert by_text[ids[2]] == "happy day"                                 # the weakest feeling is last
    assert ids[0] > ids[1]                                                # between equals the newer comes first


async def test_no_clear_emotion_is_ordered_the_same_way(session):
    for n, likes in enumerate([3, 40, 12]):
        await _tagged(session, n, NOW - (n + 1) * DAY, f"Buy now at the link {n}", likes=likes)
    data = await ms.dashboard(session, _filters(days="30"), now=NOW)
    assert [e["interactions"] for e in data["emotion_examples"]["neutral"]] == [40, 12, 3]


async def test_the_posts_api_can_sort_by_raw_interactions_and_ignores_an_unknown_sort(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    for n, likes in enumerate([7, 90, 30]):
        await _tagged(session, n, now - (n + 1) * DAY, f"post {n}", likes=likes)
    await _post(session, 9, now - DAY, text="unread one", likes=None)
    by_interactions = (await client.get("/api/metrics/posts?days=7&sort=interactions")).json()["posts"]
    assert [p["interactions"] for p in by_interactions] == [90, 30, 7, None]
    default = (await client.get("/api/metrics/posts?days=7")).json()["posts"]
    assert (await client.get("/api/metrics/posts?days=7&sort=bogus")).json()["posts"] == default
