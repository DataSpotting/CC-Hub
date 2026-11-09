"""Thumbnail impressions and click-through rate, from the YouTube Reporting API's reach report.

The Analytics API does not offer them (probe round 1: Studio only). Since September 2025 the
Reporting API does, in its bulk report ``channel_reach_basic_a1``. That API works differently:

- A *job* asks Google to write the report once a day from then on. It is created once, through the
  read-only analytics permission this app already has, and its id is kept in
  ``youtube_report_job``. History starts around when the job is made, so it is made on the first
  pull, before anything is analysed from it.
- Each day's report is a CSV *file*, listed under the job and downloaded from its ``downloadUrl``.
  Google can write a day again (a corrected file under a new id): every file is imported once
  (``youtube_report_file``), oldest first, so the newest version of a day wins.

What the CSV holds was not checked against the real channel (Google's docs were not reachable
where this was written): it is read by column name, rows for one video and day are added up (the
report may split them, for example by subscribed or not), and a file without the columns needed
stops with the columns it did have, so the next run's log says what Google sent.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from .client import YouTubeClient, YouTubeError

REACH_REPORT = "channel_reach_basic_a1"
JOB_NAME = "CypherMetrics reach"
IMPRESSIONS = "video_thumbnail_impressions"
CTR = "video_thumbnail_impressions_ctr"
NEEDED = ("date", "video_id", IMPRESSIONS)


@dataclass(slots=True)
class Reach:
    impressions: int
    #: Share of impressions that became a view, 0..1; None when Google gave no rate.
    ctr: float | None


async def _pages(client: YouTubeClient, path: str, key: str, **params: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    token = None
    while True:
        body = await client.reporting(path, **params, **({"pageToken": token} if token else {}))
        out += body.get(key) or []
        token = body.get("nextPageToken")
        if not token:
            return out


async def ensure_job(client: YouTubeClient) -> tuple[str, bool]:
    """The reach report's job id, and whether it was made just now. One already there (from an
    earlier run, or made by hand) is used rather than a second."""
    for job in await _pages(client, "jobs", "jobs"):
        if job.get("reportTypeId") == REACH_REPORT and job.get("id"):
            return str(job["id"]), False
    offered = {t.get("id") for t in await _pages(client, "reportTypes", "reportTypes")}
    if REACH_REPORT not in offered:
        raise YouTubeError(f"Google does not offer the {REACH_REPORT} report to this channel "
                           f"({len(offered)} report types offered).")
    created = await client.reporting_create("jobs", {"reportTypeId": REACH_REPORT, "name": JOB_NAME})
    if not created.get("id"):
        raise YouTubeError("Google did not return an id for the new reach report job.")
    return str(created["id"]), True


async def list_reports(client: YouTubeClient, job_id: str) -> list[dict[str, Any]]:
    """Every file Google has written for the job, oldest written first."""
    files = await _pages(client, f"jobs/{job_id}/reports", "reports")
    return sorted(files, key=lambda f: (f.get("createTime") or "", f.get("startTime") or ""))


def _day(value: str) -> date:
    value = value.strip()
    if len(value) == 8 and value.isdigit():  # the Reporting API's YYYYMMDD
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    return date.fromisoformat(value[:10])


def _number(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def parse_reach(body: str) -> dict[tuple[str, date], Reach]:
    """One file's rows, as (video id, day) -> impressions and rate.

    Rows that share a video and day are added up; the rate is weighted by impressions (clicks over
    impressions), so it is the same rate Google would give for the whole day."""
    reader = csv.DictReader(io.StringIO(body))
    heads = reader.fieldnames or []
    missing = [c for c in NEEDED if c not in heads]
    if missing:
        raise YouTubeError(f"The reach report has no {', '.join(missing)} column; it has: {', '.join(heads)[:300]}")
    sums: dict[tuple[str, date], list[float]] = {}  # key -> [impressions, clicks, impressions with a rate]
    for row in reader:
        video, shown = (row.get("video_id") or "").strip(), _number(row.get(IMPRESSIONS))
        if not video or shown is None:
            continue
        acc = sums.setdefault((video, _day(row["date"])), [0.0, 0.0, 0.0])
        acc[0] += shown
        rate = _number(row.get(CTR))
        if rate is not None:
            acc[1] += shown * rate
            acc[2] += shown
    return {key: Reach(int(round(shown)), (clicks / rated) if rated > 0 else None)
            for key, (shown, clicks, rated) in sums.items()}


def started(value: str | None) -> datetime | None:
    """Google's "2026-11-01T07:00:00Z" (sometimes with fractions of a second) to naive UTC."""
    if not value:
        return None
    whole = re.sub(r"\.\d+", "", value).replace("Z", "+00:00")
    return datetime.fromisoformat(whole).astimezone(UTC).replace(tzinfo=None)
