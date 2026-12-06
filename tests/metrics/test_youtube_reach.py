"""Thumbnail impressions and click-through: the Reporting API's reach report, against a fake Google.

The fake follows the shapes Google documents for the Reporting API (jobs, report types, report files
with a ``downloadUrl``, CSV with snake_case columns and YYYYMMDD dates); the real channel's file is to be
checked with ``probe 5``. Run through the same YouTube pull as everything else."""
import json
from datetime import date
from decimal import Decimal

import httpx
import pytest

from hub.metrics.youtube import reporting
from hub.metrics.youtube.client import YouTubeError
from tests.metrics.test_youtube_puller import ACCESS, FakeGoogle, rows, run, video

REPORTING = "https://youtubereporting.googleapis.com/v1"
HEADER = "date,channel_id,video_id,subscribed_status,video_thumbnail_impressions,video_thumbnail_impressions_ctr"


class FakeReporting(FakeGoogle):
    """FakeGoogle plus the Reporting API: one job per report type, files written by the test."""

    def __init__(self, videos, *, offered=(reporting.REACH_REPORT, "channel_basic_a2")):
        super().__init__(videos)
        self.offered = list(offered)
        self.jobs: list[dict] = []
        self.files: list[dict] = []  # each: id, startTime, createTime, body
        self.created = 0
        self.downloads: list[str] = []

    def write(self, report_id, day, body, *, created="2026-10-29T12:00:00Z"):
        self.files.append({"id": report_id, "startTime": f"{day}T07:00:00Z", "createTime": created, "body": body})

    def handle(self, request):
        url = str(request.url.copy_with(query=None))
        if not url.startswith(REPORTING):
            return super().handle(request)
        if request.headers.get("authorization") != f"Bearer {ACCESS}":
            return httpx.Response(401, json={"error": {"code": 401, "message": "no", "errors": [{"reason": "authError"}]}})
        path = url[len(REPORTING):]
        if path == "/reportTypes":
            return httpx.Response(200, json={"reportTypes": [{"id": t, "name": t} for t in self.offered]})
        if path == "/jobs" and request.method == "POST":
            body = json.loads(request.content)
            self.created += 1
            job = {"id": f"job{self.created}", "reportTypeId": body["reportTypeId"], "name": body["name"],
                   "createTime": "2026-10-28T00:00:00Z"}
            self.jobs.append(job)
            return httpx.Response(200, json=job)
        if path == "/jobs":
            return httpx.Response(200, json={"jobs": self.jobs} if self.jobs else {})
        if path.endswith("/reports"):
            listed = [{k: f[k] for k in ("id", "startTime", "createTime")} | {"downloadUrl": f"{REPORTING}/media/{f['id']}?alt=media"}
                      for f in self.files]
            return httpx.Response(200, json={"reports": listed} if listed else {})
        if path.startswith("/media/"):
            report_id = path[len("/media/"):]
            self.downloads.append(report_id)
            return httpx.Response(200, text=next(f["body"] for f in self.files if f["id"] == report_id))
        return httpx.Response(404, json={})


def channel():
    return FakeReporting([
        video("vShort", views=151, daily={"2026-10-26": [3, 4.5, 10, 8.75, 1, 0, 0, 1, 0]}),
        video("vLong", views=14, kind="videoOnDemand", duration="PT9M5S", published="2026-09-10T00:00:00Z",
              daily={"2026-10-24": [2, 1, 30, 12.5, 0, 0, 0, 0, 0]}),
    ])


REACH_SQL = ("SELECT c.external_id, s.reading_date, s.views, s.impressions, y.impressions_ctr FROM item_snapshot s "
             "JOIN content_item c ON c.id = s.content_item_id LEFT JOIN youtube_item_snapshot y ON y.item_snapshot_id = s.id "
             "WHERE s.impressions IS NOT NULL ORDER BY c.external_id, s.reading_date")


def test_a_file_is_added_up_per_video_and_day_with_the_rate_weighted_by_impressions():
    body = "\n".join([HEADER,
                      "20261026,UC1,vShort,subscribed,100,0.10",
                      "20261026,UC1,vShort,not_subscribed,300,0.02",
                      "20261027,UC1,vLong,not_subscribed,40,",
                      "20261027,UC1,,not_subscribed,9,0.5"])
    got = reporting.parse_reach(body)
    assert set(got) == {("vShort", date(2026, 10, 26)), ("vLong", date(2026, 10, 27))}
    short = got[("vShort", date(2026, 10, 26))]
    assert short.impressions == 400 and short.ctr == pytest.approx((10 + 6) / 400)
    assert got[("vLong", date(2026, 10, 27))].ctr is None  # no rate given: none made up
    with pytest.raises(YouTubeError, match="no video_thumbnail_impressions column; it has: date, video_id, views"):
        reporting.parse_reach("date,video_id,views\n20261026,vShort,3\n")


def test_googles_times_are_read_as_naive_utc():
    assert str(reporting.started("2026-11-01T07:00:00Z")) == "2026-11-01 07:00:00"
    assert str(reporting.started("2026-11-01T07:00:00.123456789Z")) == "2026-11-01 07:00:00"
    assert reporting.started(None) is None


async def test_the_first_pull_asks_for_the_report_once_and_later_pulls_reuse_the_job(migrated):
    fake = channel()
    report = await run(migrated, fake)
    assert report.ok and report.reach_files == 0 and "reach" not in report.skipped
    assert fake.created == 1 and await rows(migrated, "SELECT report_type_id, job_id FROM youtube_report_job") == [
        (reporting.REACH_REPORT, "job1")]
    await run(migrated, fake)
    assert fake.created == 1  # remembered: no second job


async def test_a_job_made_elsewhere_is_used_rather_than_a_second(migrated):
    fake = channel()
    fake.jobs.append({"id": "byhand", "reportTypeId": reporting.REACH_REPORT, "name": "made by hand"})
    await run(migrated, fake)
    assert fake.created == 0 and (await rows(migrated, "SELECT job_id FROM youtube_report_job"))[0][0] == "byhand"


async def test_impressions_land_on_the_daily_rows_and_a_day_without_views_keeps_views_empty(migrated):
    fake = channel()
    fake.write("r1", "2026-10-26", "\n".join([HEADER, "20261026,UC1,vShort,subscribed,100,0.10",
                                              "20261026,UC1,vShort,not_subscribed,300,0.02",
                                              "20261026,UC1,vPrivate,subscribed,50,0.1"]))
    fake.write("r2", "2026-10-27", "\n".join([HEADER, "20261027,UC1,vLong,subscribed,40,0.05"]))
    report = await run(migrated, fake)
    assert report.ok and report.reach_files == 2 and report.reach_rows == 2  # vPrivate is not in the listing
    assert await rows(migrated, REACH_SQL) == [
        ("vLong", date(2026, 10, 27), None, 40, Decimal("0.050000")),  # impressions, but no Analytics row that day
        ("vShort", date(2026, 10, 26), 3, 400, Decimal("0.040000")),   # the Analytics row, now with its reach
    ]
    stored = await rows(migrated, "SELECT report_id, rows_stored, start_time FROM youtube_report_file ORDER BY report_id")
    assert [(r[0], r[1], str(r[2])) for r in stored] == [("r1", 1, "2026-10-26 07:00:00"), ("r2", 1, "2026-10-27 07:00:00")]


async def test_each_file_is_read_once_and_a_rewritten_day_replaces_the_old_numbers(migrated):
    fake = channel()
    fake.write("r1", "2026-10-26", "\n".join([HEADER, "20261026,UC1,vShort,subscribed,100,0.10"]))
    await run(migrated, fake)
    fake.write("r1b", "2026-10-26", "\n".join([HEADER, "20261026,UC1,vShort,subscribed,120,0.05"]), created="2026-10-30T12:00:00Z")
    report = await run(migrated, fake)
    assert fake.downloads == ["r1", "r1b"] and report.reach_files == 1
    assert (await rows(migrated, REACH_SQL))[0][3:] == (120, Decimal("0.050000"))
    # And a re-read of the day's Analytics numbers keeps the reach.
    assert (await rows(migrated, REACH_SQL))[0][2] == 3


async def test_a_file_that_cannot_be_read_is_skipped_and_tried_again_without_stopping_the_pull(migrated):
    fake = channel()
    fake.write("bad", "2026-10-25", "date,video_id,views\n20261025,vShort,3\n")
    fake.write("good", "2026-10-26", "\n".join([HEADER, "20261026,UC1,vShort,subscribed,100,0.10"]))
    report = await run(migrated, fake)
    assert report.ok and report.reach_files == 1 and "no video_thumbnail_impressions" in report.skipped["reach file bad"]
    await run(migrated, fake)
    assert fake.downloads.count("bad") == 2 and fake.downloads.count("good") == 1


async def test_a_channel_google_will_not_give_the_report_still_finishes_its_pull(migrated):
    fake = FakeReporting([video("vShort", views=151)], offered=("channel_basic_a2",))
    report = await run(migrated, fake)
    assert report.ok and "does not offer the channel_reach_basic_a1 report" in report.skipped["reach"]
    assert fake.created == 0
    complete = await rows(migrated, "SELECT COUNT(*) FROM pull_cursor WHERE stream = 'complete'")
    assert complete == [(1,)]  # so the pull is not repeated every hour for it


def test_a_video_has_a_click_through_rate_only_on_enough_impressions():
    from hub.metrics.insights import youtube as yti

    base = {"published": date(2026, 1, 1), "views": 500, "views_28": 400, "avp": 50.0, "likes": 5, "comments": 1,
            "shares": 0, "subs": 1, "impressions": 0, "rated": 0, "clicks": 0.0}
    assert yti.metric_values(base, date(2026, 11, 1))["ctr"] is None
    seen = {**base, "impressions": 1000, "rated": 1000, "clicks": 45.0}
    assert yti.metric_values(seen, date(2026, 11, 1))["ctr"] == pytest.approx(4.5)
    few = {**base, "impressions": yti.MIN_IMPRESSIONS - 1, "rated": yti.MIN_IMPRESSIONS - 1, "clicks": 50.0}
    assert yti.metric_values(few, date(2026, 11, 1))["ctr"] is None
