"""The YouTube pull, against a fake Google that follows the rules the real channel showed."""
from datetime import date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from cypher_metrics.youtube import client as client_module

from cypher_metrics.config import Settings
from cypher_metrics.db import make_engine
from cypher_metrics.youtube.client import YouTubeClient
from cypher_metrics.youtube.puller import YouTubePuller, seconds

NOW = datetime(2026, 10, 30, 10, 0)
ACCESS = "access-token-DO-NOT-LEAK"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Google's retries wait seconds in production; tests keep the retries and drop the waiting."""
    monkeypatch.setattr(client_module, "RETRY_DELAYS", (0.0, 0.0))


def video(key, *, published="2026-10-19T15:08:42Z", views=10, kind="shorts", privacy="public", duration="PT1M58S",
          daily=None, **over):
    base = dict(id=key, published=published, title=f"Title {key}", description=f"About {key}", duration=duration, privacy=privacy,
                views=views, likes=1, comments=0, kind=kind, daily=daily or {}, types={"YT_SEARCH": (views, 1.5)},
                sites={"facebook.com": (1, 0.5)}, terms={"union strike folk song": 2}, curve=[(0.01, 1.2, 0.6), (0.02, 1.1, 0.5)])
    return {**base, **over}


class FakeGoogle:
    """Refuses what Google refused: video,day with no video list, more than 200 ids, day with referrers."""

    def __init__(self, videos, *, subscribers="499", hidden=False):
        self.videos = {v["id"]: v for v in videos}
        self.hidden_videos: set[str] = set()  # not in the listing, but videos.list still knows them
        self.subscribers, self.hidden, self.page = subscribers, hidden, 2
        self.analytics_calls: list[dict] = []
        self.fail = {}  # dimensions -> (status, reason): always refused
        self.flaky: dict[str, int] = {}  # dimensions -> how many 500s before it answers
        self.poison: set[str] = set()  # a batch with one of these in a video,day request always gets a 500
        self.playlists: dict[str, tuple[str, list[str]]] = {}  # the channel's playlists: id -> (title, video ids)
        self.comment_threads: list[dict] = []  # commentThreads items, newest first
        self.comments_refused = False

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        url = str(request.url.copy_with(query=None))
        q = dict(request.url.params)
        if url.endswith("/token"):
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600})
        if request.headers.get("authorization") != f"Bearer {ACCESS}":
            return httpx.Response(401, json={"error": {"code": 401, "message": "no", "errors": [{"reason": "authError"}]}})
        if url.endswith("/channels"):
            return httpx.Response(200, json={"items": [{"id": "UC1", "snippet": {"title": "Cypher Report", "publishedAt": "2026-09-01T00:00:00Z"},
                                  "statistics": {"subscriberCount": self.subscribers, "hiddenSubscriberCount": self.hidden,
                                                 "videoCount": str(len(self.videos))},
                                  "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
        if url.endswith("/commentThreads"):
            if self.comments_refused:
                return httpx.Response(403, json={"error": {"code": 403, "message": "Insufficient Permission",
                                                           "errors": [{"reason": "insufficientPermissions"}]}})
            start = int(q.get("pageToken", 0))
            size = int(q.get("maxResults", 20))
            body = {"items": self.comment_threads[start:start + size]}
            if start + size < len(self.comment_threads):
                body["nextPageToken"] = str(start + size)
            return httpx.Response(200, json=body)
        if url.endswith("/playlists"):
            return httpx.Response(200, json={"items": [{"id": pid, "snippet": {"title": title}, "contentDetails": {"itemCount": len(ids)}}
                                                       for pid, (title, ids) in self.playlists.items()]})
        if url.endswith("/playlistItems") and q.get("playlistId") in self.playlists:
            ids = self.playlists[q["playlistId"]][1]
            start = int(q.get("pageToken", 0))
            body = {"items": [{"contentDetails": {"videoId": k}} for k in ids[start:start + self.page]]}
            if start + self.page < len(ids):
                body["nextPageToken"] = str(start + self.page)
            return httpx.Response(200, json=body)
        if url.endswith("/playlistItems"):
            listed = [k for k in self.videos if k not in self.hidden_videos]
            start = int(q.get("pageToken", 0))
            chunk = listed[start:start + self.page]
            body = {"items": [{"contentDetails": {"videoId": k}} for k in chunk]}
            if start + self.page < len(listed):
                body["nextPageToken"] = str(start + self.page)
            return httpx.Response(200, json=body)
        if url.endswith("/videos"):
            found = [self.videos[k] for k in q["id"].split(",") if k in self.videos]
            return httpx.Response(200, json={"items": [{
                "id": v["id"],
                "snippet": {"title": v["title"], "description": v["description"], "publishedAt": v["published"]},
                "contentDetails": {"duration": v["duration"]},
                "statistics": {"viewCount": str(v["views"]), "likeCount": str(v["likes"]), "commentCount": str(v["comments"])},
                "status": {"privacyStatus": v["privacy"]}} for v in found]})
        if url.startswith("https://youtubereporting.googleapis.com/"):
            # The reach report (test_youtube_reach.py has the full fake): offered, no files yet.
            if url.endswith("/reportTypes"):
                return httpx.Response(200, json={"reportTypes": [{"id": "channel_reach_basic_a1"}]})
            if url.endswith("/jobs") and request.method == "POST":
                return httpx.Response(200, json={"id": "job1", "reportTypeId": "channel_reach_basic_a1"})
            return httpx.Response(200, json={})
        if url.endswith("/reports"):
            return self.report(q)
        return httpx.Response(404, json={})

    def refuse(self, message="The query is not supported."):
        return httpx.Response(400, json={"error": {"code": 400, "message": message, "errors": [{"reason": "badRequest"}]}})

    def report(self, q):
        self.analytics_calls.append(q)
        dims, filters = q.get("dimensions", ""), q.get("filters", "")
        if dims in self.fail:
            status, reason = self.fail[dims]
            return httpx.Response(status, json={"error": {"code": status, "message": reason, "errors": [{"reason": reason}]}})
        if "video==" not in filters:
            return self.refuse()
        first, *rest = filters.split(";")
        ids = first[len("video=="):].split(",")
        if len(ids) > 200:
            return self.refuse("too many ids")
        if dims == "insightTrafficSourceDetail" and int(q.get("maxResults", 10000)) > 25:
            return httpx.Response(500, json={"error": {"code": 500, "message": "Internal error encountered.",
                                                       "errors": [{"reason": "FIELD_UNKNOWN_VALUE"}]}})
        if self.flaky.get(dims, 0) > 0:
            self.flaky[dims] -= 1
            return httpx.Response(500, json={"error": {"code": 500, "message": "An internal error has occurred.",
                                                       "errors": [{"reason": "internalError"}]}})
        if dims == "video,day" and self.poison & set(ids):
            return httpx.Response(500, json={"error": {"code": 500, "message": "An internal error has occurred.",
                                                       "errors": [{"reason": "internalError"}]}})
        lo, hi = q["startDate"], q["endDate"]
        rows, heads = [], []
        if dims == "video,day":
            heads = ["video", "day", "views", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage",
                     "likes", "comments", "shares", "subscribersGained", "subscribersLost"]
            for k in ids:
                for day, m in sorted(self.videos.get(k, {}).get("daily", {}).items()):
                    if lo <= day <= hi:
                        rows.append([k, day, *m])
            rows.sort(key=lambda r: r[1])
        elif dims == "video,creatorContentType":
            heads = ["video", "creatorContentType", "views"]
            rows = [[k, self.videos[k]["kind"], self.videos[k]["views"]] for k in ids if k in self.videos and self.videos[k]["views"] > 0]
        elif dims == "insightTrafficSourceType":
            heads = ["insightTrafficSourceType", "views", "estimatedMinutesWatched"]
            rows = [[t, *vals] for t, vals in self.videos[ids[0]]["types"].items()]
        elif dims == "insightTrafficSourceDetail" and rest and "EXT_URL" in rest[0]:
            heads = ["insightTrafficSourceDetail", "views", "estimatedMinutesWatched"]
            rows = [[s, *vals] for s, vals in self.videos[ids[0]]["sites"].items()]
        elif dims == "insightTrafficSourceDetail" and rest and "YT_SEARCH" in rest[0]:
            heads = ["insightTrafficSourceDetail", "views"]
            rows = [[t, n] for t, n in self.videos[ids[0]]["terms"].items()]
        elif dims == "elapsedVideoTimeRatio" and rest and "audienceType==ORGANIC" in rest[0]:
            heads = ["elapsedVideoTimeRatio", "audienceWatchRatio", "relativeRetentionPerformance"]
            rows = [list(p) for p in self.videos[ids[0]]["curve"]]
        else:
            return self.refuse()
        start, size = int(q.get("startIndex", 1)) - 1, int(q.get("maxResults", 10000))
        page = rows[start:start + size]
        return httpx.Response(200, json={"columnHeaders": [{"name": h} for h in heads], **({"rows": page} if page else {})})


def settings(db: Settings, **over) -> Settings:
    data = db.model_dump()
    data.update(youtube_client_id="cid", youtube_client_secret="secret", youtube_refresh_token="refresh", **over)
    return Settings(_env_file=None, **data)


async def run(db, fake, *, now=NOW, reread_from=None, **over):
    s = settings(db, **over)
    engine = make_engine(s)
    try:
        async with YouTubeClient(s, transport=fake.transport()) as client:
            return await YouTubePuller(engine, client, s, now=now, reread_from=reread_from).run()
    finally:
        await engine.dispose()


async def rows(db, sql, **params):
    engine = make_engine(db)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params)).all()
    finally:
        await engine.dispose()


async def rows_exec(db, sql, **params):
    engine = make_engine(db)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params)
    finally:
        await engine.dispose()


def channel():
    return FakeGoogle([
        video("vShort", views=151, daily={"2026-10-21": [0, 0, 0, 0, 0, 0, 0, 0, 0], "2026-10-26": [3, 4.5, 10, 8.75, 1, 0, 0, 1, 0]}),
        video("vLong", views=14, kind="videoOnDemand", duration="PT9M5S", published="2026-09-10T00:00:00Z",
              daily={"2026-10-24": [2, 1, 30, 12.5, 0, 0, 0, 0, 0]}),
        video("vQuiet", views=0, published="2026-10-28T00:00:00Z"),
    ])


def test_durations():
    assert seconds("PT1M58S") == 118 and seconds("PT9M5S") == 545 and seconds("PT3H") == 10800
    assert seconds("P1DT1H") == 90000 and seconds("PT0S") == 0 and seconds("garbage") is None and seconds(None) is None


async def test_first_run_stores_videos_kinds_daily_rows_sources_and_retention(migrated):
    fake = channel()
    report = await run(migrated, fake)
    assert report.ok and report.videos == 3

    acct = await rows(migrated, "SELECT a.external_id, a.handle FROM account a JOIN source s ON s.id=a.source_id WHERE s.name='youtube'")
    assert acct == [("UC1", "Cypher Report")]
    items = await rows(migrated, "SELECT external_id, kind, duration_seconds, availability, origin FROM content_item ORDER BY external_id")
    assert items == [("vLong", "video", 545, "public", "manual"), ("vQuiet", "video", 118, "public", "manual"),
                     ("vShort", "short", 118, "public", "manual")]  # kind came from Google, not from the length
    assert (await rows(migrated, "SELECT followers, posts_count FROM account_snapshot"))[0] == (499, 3)
    assert {r[0] for r in await rows(migrated, "SELECT kind FROM content_text")} == {"title", "description"}

    cumulative = await rows(migrated, "SELECT c.external_id, s.views, s.likes FROM item_snapshot s JOIN content_item c ON c.id=s.content_item_id "
                                      "WHERE s.basis='cumulative' ORDER BY c.external_id")
    assert cumulative == [("vLong", 14, 1), ("vQuiet", 0, 1), ("vShort", 151, 1)]

    daily = await rows(migrated, "SELECT c.external_id, s.reading_date, s.views, y.watch_time_minutes, y.average_view_duration, y.subscribers_gained "
                                 "FROM item_snapshot s JOIN content_item c ON c.id=s.content_item_id "
                                 "JOIN youtube_item_snapshot y ON y.item_snapshot_id=s.id WHERE s.basis='daily' ORDER BY s.reading_date")
    assert [(d[0], str(d[1]), d[2]) for d in daily] == [("vShort", "2026-10-21", 0), ("vLong", "2026-10-24", 2), ("vShort", "2026-10-26", 3)]
    assert (float(daily[2][3]), daily[2][4], daily[2][5]) == (4.5, 10, 1)  # days Google left out are not stored as zero

    traffic = await rows(migrated, "SELECT c.external_id, t.source_type, t.referrer, t.views FROM traffic_snapshot t "
                                   "JOIN item_snapshot s ON s.id=t.item_snapshot_id JOIN content_item c ON c.id=s.content_item_id "
                                   "WHERE c.external_id='vShort' ORDER BY t.source_type")
    assert traffic == [("vShort", "EXT_URL", "facebook.com", 1), ("vShort", "YT_SEARCH", "", 151)]
    assert (await rows(migrated, "SELECT term, views FROM search_term_snapshot LIMIT 1")) == [("union strike folk song", 2)]
    assert (await rows(migrated, "SELECT COUNT(*) FROM youtube_retention_point"))[0][0] == 4  # two videos with views, two points each
    # The video with no views yet is not asked about.
    assert report.detailed == 2 and report.classified == 2
    assert {r[0] for r in await rows(migrated, "SELECT status FROM reading_run")} == {"ok"}
    assert (await rows(migrated, "SELECT COUNT(*) FROM pull_cursor WHERE stream='complete'"))[0][0] == 1


async def test_it_only_ever_asks_the_questions_google_answered(migrated):
    fake = channel()
    await run(migrated, fake)
    for call in fake.analytics_calls:
        assert "video==" in call["filters"], call  # never video,day without a list of ids
        assert call["dimensions"] != "day,insightTrafficSourceDetail"
        assert "SHORTS" not in call["filters"]
    daily = [c for c in fake.analytics_calls if c["dimensions"] == "video,day"]
    assert daily and daily[0]["startDate"] == "2026-09-01"  # the first run goes back to the channel's creation
    assert all(c["endDate"] == "2026-10-29" for c in daily)  # yesterday: today is not reported yet


async def test_batches_never_exceed_the_configured_size(migrated):
    fake = FakeGoogle([video(f"v{i}", views=1) for i in range(5)])
    await run(migrated, fake, youtube_batch_size=2)
    for call in fake.analytics_calls:
        if call["dimensions"] in ("video,day", "video,creatorContentType"):
            assert len(call["filters"][len("video=="):].split(",")) <= 2
    assert len([c for c in fake.analytics_calls if c["dimensions"] == "video,day"]) == 3


async def test_a_second_run_the_same_day_changes_nothing(migrated):
    fake = channel()
    await run(migrated, fake)
    before = [(await rows(migrated, f"SELECT COUNT(*) FROM {t}"))[0][0] for t in
              ("content_item", "item_snapshot", "traffic_snapshot", "youtube_retention_point", "content_text", "account_snapshot")]
    await run(migrated, fake)
    after = [(await rows(migrated, f"SELECT COUNT(*) FROM {t}"))[0][0] for t in
             ("content_item", "item_snapshot", "traffic_snapshot", "youtube_retention_point", "content_text", "account_snapshot")]
    assert before == after


async def test_the_next_day_re_reads_only_recent_days_and_details_only_what_moved(migrated):
    fake = channel()
    await run(migrated, fake)
    fake.analytics_calls.clear()
    fake.videos["vShort"]["views"] = 160
    fake.videos["vShort"]["daily"]["2026-10-29"] = [9, 3, 20, 5.0, 0, 0, 0, 0, 0]
    await run(migrated, fake, now=NOW + timedelta(days=1))

    daily = [c for c in fake.analytics_calls if c["dimensions"] == "video,day"]
    assert daily[0]["startDate"] == (date(2026, 10, 29) - timedelta(days=13)).isoformat()  # last 14 days, not the whole history
    detail = [c for c in fake.analytics_calls if c["dimensions"] == "insightTrafficSourceType"]
    assert [c["filters"] for c in detail] == ["video==vShort"]  # vLong did not move
    assert not [c for c in fake.analytics_calls if c["dimensions"] == "elapsedVideoTimeRatio"]  # retention is read weekly
    assert (await rows(migrated, "SELECT views FROM item_snapshot WHERE reading_date='2026-10-29'")) == [(9,)]
    sums = await rows(migrated, "SELECT COUNT(*) FROM item_snapshot s JOIN content_item c ON c.id=s.content_item_id "
                                "WHERE s.basis='cumulative' AND c.external_id='vShort'")
    assert sums[0][0] == 2  # a growth series: one lifetime reading per day


async def test_a_recent_day_google_revises_is_overwritten(migrated):
    fake = channel()
    await run(migrated, fake)
    fake.videos["vShort"]["daily"]["2026-10-26"] = [5, 9.0, 10, 8.75, 1, 0, 0, 1, 0]
    await run(migrated, fake, now=NOW + timedelta(days=1))
    assert (await rows(migrated, "SELECT views FROM item_snapshot WHERE reading_date='2026-10-26'")) == [(5,)]
    assert (await rows(migrated, "SELECT COUNT(*) FROM item_snapshot WHERE reading_date='2026-10-26'"))[0][0] == 1


async def test_the_detail_cap_leaves_a_backlog_that_later_days_work_through(migrated):
    fake = FakeGoogle([video(f"v{i}", views=10 + i) for i in range(5)])
    first = await run(migrated, fake, youtube_detail_max=2)
    assert first.detailed == 2
    second = await run(migrated, fake, now=NOW + timedelta(days=1), youtube_detail_max=2)
    third = await run(migrated, fake, now=NOW + timedelta(days=2), youtube_detail_max=2)
    assert (second.detailed, third.detailed) == (2, 1)
    done = (await rows(migrated, "SELECT COUNT(DISTINCT s.content_item_id) FROM traffic_snapshot t JOIN item_snapshot s ON s.id=t.item_snapshot_id"))[0][0]
    assert done == 5


async def test_a_video_google_no_longer_returns_is_removed_but_a_private_one_stays(migrated):
    fake = channel()
    await run(migrated, fake)
    fake.hidden_videos = {"vLong"}  # gone from the listing but still known: private
    del fake.videos["vQuiet"]  # gone entirely
    await run(migrated, fake, now=NOW + timedelta(days=1))
    state = dict(await rows(migrated, "SELECT external_id, availability FROM content_item"))
    assert state == {"vLong": "public", "vQuiet": "removed", "vShort": "public"}


async def test_a_private_video_is_recorded_as_private(migrated):
    fake = FakeGoogle([video("vSecret", privacy="private")])
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT availability FROM content_item")) == [("private",)]


async def test_hidden_subscribers_are_null_not_zero(migrated):
    await run(migrated, FakeGoogle([video("v1")], hidden=True))
    assert (await rows(migrated, "SELECT followers FROM account_snapshot")) == [(None,)]


async def test_a_spent_quota_stops_the_run_and_it_is_not_marked_complete(migrated):
    fake = channel()
    fake.fail = {"video,creatorContentType": (403, "quotaExceeded")}
    report = await run(migrated, fake)
    assert not report.ok and "classify" in report.stopped
    assert "daily" not in report.stopped and not [c for c in fake.analytics_calls if c["dimensions"] == "video,day"]  # nothing after it ran
    assert (await rows(migrated, "SELECT COUNT(*) FROM pull_cursor WHERE stream='complete'"))[0][0] == 0
    assert (await rows(migrated, "SELECT COUNT(*) FROM reading_run WHERE status='error'"))[0][0] == 1


async def test_one_refused_query_keeps_the_videos_other_data_and_names_what_failed(migrated):
    fake = channel()
    fake.fail = {"elapsedVideoTimeRatio": (400, "badRequest")}
    report = await run(migrated, fake)
    assert report.ok  # retention being refused is not the run's failure
    assert report.skipped["vShort"] == "retention: HTTP 400 badRequest"
    assert report.detailed == 2
    assert (await rows(migrated, "SELECT COUNT(*) FROM traffic_snapshot"))[0][0] > 0  # the sources and referrers were kept
    assert (await rows(migrated, "SELECT COUNT(*) FROM youtube_retention_point"))[0][0] == 0


async def test_a_video_where_every_query_is_refused_is_skipped_whole(migrated):
    fake = channel()
    fake.fail = {"insightTrafficSourceType": (400, "badRequest"), "insightTrafficSourceDetail": (400, "badRequest"),
                 "elapsedVideoTimeRatio": (400, "badRequest")}
    report = await run(migrated, fake)
    assert report.ok and report.detailed == 0
    assert "sources" in report.skipped["vShort"] and "referrers" in report.skipped["vShort"] and "retention" in report.skipped["vShort"]


async def test_a_momentary_server_error_is_retried_and_leaves_no_trace(migrated):
    fake = channel()
    fake.flaky = {"insightTrafficSourceType": 2, "video,day": 1}
    report = await run(migrated, fake)
    assert report.ok and not report.skipped and report.detailed == 2 and report.daily_rows == 3


async def test_each_retry_is_logged_with_the_request_so_a_run_that_went_through_still_shows_it(migrated, caplog):
    fake = channel()
    fake.flaky = {"video,day": 1}
    with caplog.at_level("WARNING", logger="cypher_metrics.youtube.client"):
        await run(migrated, fake)
    retries = [r.getMessage() for r in caplog.records if "retry" in r.getMessage()]
    assert len(retries) == 1
    assert "HTTP 500 internalError; retry 1 of 2" in retries[0] and "dimensions=video,day" in retries[0]
    assert ACCESS not in caplog.text


async def test_a_server_error_that_will_not_clear_is_reported_with_the_request_that_caused_it(migrated):
    fake = channel()
    fake.fail = {"insightTrafficSourceType": (500, "internalError")}
    report = await run(migrated, fake)
    assert report.ok and report.detailed == 2  # the other queries still stored their data
    assert report.skipped["vShort"] == "sources: HTTP 500 internalError"
    calls = [c for c in fake.analytics_calls if c["dimensions"] == "insightTrafficSourceType" and "vShort" in c["filters"]]
    assert len(calls) == 3  # the first try and both retries


async def test_the_referrer_and_search_reports_ask_for_the_top_25_only(migrated):
    fake = channel()
    await run(migrated, fake)
    for call in fake.analytics_calls:
        if call["dimensions"] == "insightTrafficSourceDetail":
            assert call["maxResults"] == "25" and "startIndex" not in call  # Google's limit for those reports; never paged


async def test_one_bad_video_in_a_batch_is_found_and_left_out_not_the_whole_run_stopped(migrated):
    fake = FakeGoogle([video(f"v{i}", views=5, daily={"2026-10-20": [i + 1, 0, 0, 0, 0, 0, 0, 0, 0]}) for i in range(6)])
    fake.poison = {"v3"}
    report = await run(migrated, fake, youtube_batch_size=6)
    assert report.ok
    assert set(report.skipped) >= {"v3 (daily)"}
    stored = {r[0] for r in await rows(migrated, "SELECT c.external_id FROM item_snapshot s JOIN content_item c ON c.id=s.content_item_id WHERE s.basis='daily'")}
    assert stored == {"v0", "v1", "v2", "v4", "v5"}
    # The window had a gap, so it will be read again rather than marked done.
    assert (await rows(migrated, "SELECT COUNT(*) FROM pull_cursor WHERE stream='daily_through'"))[0][0] == 0

    fake.poison = set()  # Google recovers
    again = await run(migrated, fake, now=NOW + timedelta(days=1), youtube_batch_size=6)
    assert not [k for k in again.skipped if k.endswith("(daily)")]
    stored = {r[0] for r in await rows(migrated, "SELECT c.external_id FROM item_snapshot s JOIN content_item c ON c.id=s.content_item_id WHERE s.basis='daily'")}
    assert "v3" in stored


async def test_numbers_are_stored_at_the_precision_of_their_columns(migrated):
    fake = FakeGoogle([video("v1", views=3, daily={"2026-10-20": [3, 4.123456, 10.6, 8.749999, 0, 0, 0, 0, 0]},
                             curve=[(0.01, 1.193912345, 0.677812345)])])
    await run(migrated, fake)
    pct, watch = (await rows(migrated, "SELECT y.average_view_percentage, y.watch_time_minutes FROM youtube_item_snapshot y"))[0]
    assert (float(pct), float(watch)) == (8.75, 4.12)
    point = (await rows(migrated, "SELECT audience_watch_ratio, relative_retention_performance FROM youtube_retention_point"))[0]
    assert (float(point[0]), float(point[1])) == (1.19391, 0.67781)


async def test_paging_follows_pages_smaller_than_the_page_size_wants(migrated):
    fake = FakeGoogle([video("v1", views=3, daily={f"2026-10-{d:02d}": [1, 0, 0, 0, 0, 0, 0, 0, 0] for d in range(10, 17)})])
    await run(migrated, fake, youtube_page_size=3)
    assert (await rows(migrated, "SELECT COUNT(*) FROM item_snapshot WHERE basis='daily'"))[0][0] == 7
    starts = [c["startIndex"] for c in fake.analytics_calls if c["dimensions"] == "video,day"]
    assert starts == ["1", "4", "7"]


async def test_no_secret_is_ever_stored(migrated):
    await run(migrated, channel())
    dump = []
    for table in ("reading_run", "content_item", "account", "pull_cursor"):
        dump += [str(r) for r in await rows(migrated, f"SELECT * FROM {table}")]
    for secret in ("secret", "refresh", ACCESS):
        assert secret not in " ".join(dump)


async def test_a_negative_daily_count_is_stored_as_it_is(migrated):
    """The first real pull met -1 likes on a day in 2021: a like taken back that day."""
    fake = FakeGoogle([video("v1", views=3, daily={"2026-09-05": [0, 0, 0, 0, -1, 0, 0, 0, 0], "2026-10-20": [2, 0, 0, 0, 1, 0, 0, 0, 0]})])
    report = await run(migrated, fake)
    assert report.ok and not [k for k in report.skipped if "(daily row)" in k]
    assert (await rows(migrated, "SELECT likes FROM item_snapshot WHERE reading_date='2026-09-05'")) == [(-1,)]


async def test_a_row_the_database_refuses_is_skipped_and_named_and_the_run_goes_on(migrated):
    fake = FakeGoogle([video("v1", views=3, daily={"2026-10-19": [10 ** 30, 0, 0, 0, 0, 0, 0, 0, 0],
                                                    "2026-10-20": [2, 0, 0, 0, 1, 0, 0, 0, 0]})])
    report = await run(migrated, fake)
    assert report.ok
    assert [k for k in report.skipped if k == "v1 2026-10-19 (daily row)"]
    assert (await rows(migrated, "SELECT reading_date, views FROM item_snapshot WHERE basis='daily'")) == [(date(2026, 10, 20), 2)]
    assert (await rows(migrated, "SELECT COUNT(*) FROM pull_cursor WHERE stream='daily_through'"))[0][0] == 1  # not held back


async def test_nothing_a_source_does_can_end_the_process(migrated, monkeypatch):
    from cypher_metrics import run as run_module
    from cypher_metrics.youtube import puller as puller_module

    async def boom(self):
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(puller_module.YouTubePuller, "run", boom)
    s = settings(migrated)
    engine = make_engine(s)
    try:
        assert await run_module.pull_youtube(engine, s) is False
    finally:
        await engine.dispose()


async def test_a_looped_short_can_average_far_over_100_percent_of_itself(migrated):
    """The real channel sent a day at or above 10,000%, which the first column width refused."""
    fake = FakeGoogle([video("v1", views=3, daily={"2026-10-20": [3, 0.5, 40, 12345.67, 0, 0, 0, 0, 0]})])
    report = await run(migrated, fake)
    assert report.ok and not report.skipped
    assert [float(r[0]) for r in await rows(migrated, "SELECT average_view_percentage FROM youtube_item_snapshot")] == [12345.67]


async def test_a_refused_row_is_logged_with_what_google_sent(migrated, caplog):
    fake = FakeGoogle([video("v1", views=3, daily={"2026-10-19": [10 ** 30, 0, 0, 0, 0, 0, 0, 0, 0]})])
    with caplog.at_level("WARNING", logger="cypher_metrics.youtube.puller"):
        await run(migrated, fake)
    assert "v1 2026-10-19 not stored" in caplog.text and str(10 ** 30) in caplog.text


async def test_re_reading_from_a_day_fetches_a_row_an_older_run_missed_without_moving_the_cursor_back(migrated):
    fake = FakeGoogle([video("v1", views=3, published="2026-09-02T00:00:00Z",
                             daily={"2026-09-05": [2, 0, 0, 0, 0, 0, 0, 0, 0], "2026-10-20": [2, 0, 0, 0, 1, 0, 0, 0, 0]})])
    await run(migrated, fake)
    await rows_exec(migrated, "DELETE FROM item_snapshot WHERE reading_date='2026-09-05'")  # as if refused back then
    cursor = (await rows(migrated, "SELECT after_id FROM pull_cursor WHERE stream='daily_through'"))[0][0]

    await run(migrated, fake)  # a plain run only re-reads the recent days
    assert not await rows(migrated, "SELECT 1 FROM item_snapshot WHERE reading_date='2026-09-05'")

    fake.analytics_calls.clear()
    await run(migrated, fake, reread_from=date(2026, 9, 1))
    assert [c["startDate"] for c in fake.analytics_calls if c["dimensions"] == "video,day"][0] == "2026-09-01"
    assert (await rows(migrated, "SELECT views FROM item_snapshot WHERE reading_date='2026-09-05'")) == [(2,)]
    assert (await rows(migrated, "SELECT after_id FROM pull_cursor WHERE stream='daily_through'"))[0][0] == cursor


def test_the_pull_command_takes_a_re_read_date_for_youtube_only():
    from cypher_metrics.pull import parse

    assert parse([]) == ("", None, False)
    assert parse(["youtube"]) == ("youtube", None, False)
    assert parse(["youtube", "--from", "2026-07-01"]) == ("youtube", date(2026, 7, 1), False)
    assert parse(["posting", "--reread"]) == ("posting", None, True)
    assert parse(["youtube", "--reread"]) is None
    assert parse(["posting", "--from", "2026-07-01"]) is None
    assert parse(["youtube", "--from", "July"]) is None
    assert parse(["youtube", "--from"]) is None
    assert parse(["--from", "2026-07-01"]) is None


async def test_a_video_with_live_stream_views_is_stored_as_live_and_the_rest_are_unchanged(migrated):
    fake = FakeGoogle([video("vLive", views=90, kind="liveStream", duration="PT1H2M3S", published="2026-09-10T00:00:00Z"),
                       video("vLong", views=14, kind="videoOnDemand", duration="PT9M5S", published="2026-09-10T00:00:00Z"),
                       video("vShort", views=151)])
    report = await run(migrated, fake)
    assert report.ok
    kinds = await rows(migrated, "SELECT external_id, kind FROM content_item ORDER BY external_id")
    assert kinds == [("vLive", "live"), ("vLong", "video"), ("vShort", "short")]
