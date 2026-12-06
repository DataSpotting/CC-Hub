"""Pull the channel's videos and their numbers from YouTube into the metrics database.

Built from what the real channel answered (probe rounds 1 and 2), not from memory
of the docs; see CLAUDE.md. In short:

- Every video, every run, from the Data API: details, and the public lifetime counts.
  Those become one *cumulative* snapshot per video per UTC day (``source_ref``
  ``youtube:stats:<video>:<day>``), the series that shows growth.
- Daily numbers from the Analytics API, ``basis = 'daily'``: ``video,day`` only with a
  list of video ids (never without), batched. Google leaves out days with no
  activity, so a missing row means nothing happened, and it is never stored as zero.
  The last ``YOUTUBE_REREAD_DAYS`` are re-read and overwritten because Google revises
  them. The first run goes back to the channel's creation, in resumable chunks.
- Shorts (and live streams, ``liveStream``: any views of that type make a video "live") are told apart with ``video,creatorContentType`` (lower-case ``shorts`` /
  ``videoOnDemand`` values), for videos that are new or whose views changed.
- The channel's playlists and which videos are in each, for the Shows page (a video's show).
- Comments and replies under the channel's videos (``commentThreads``, newest first, only what is
  newer than the last stored after the first run), for the Comments page.
- Thumbnail impressions and click-through come from the Reporting API's reach report
  (``reporting.py``): a job made once, then each day's file imported onto the video's daily row.
- Where views came from, referring sites, search terms and audience retention are
  lifetime figures (Google cannot split them by day), so they are kept with that day's
  cumulative snapshot, and only for videos whose views changed (plus any never yet
  looked at), at most ``YOUTUBE_DETAIL_MAX`` a run.

Idempotent: every write is an upsert or replaces a snapshot's own child rows. A failure
of one video's detail never stops the run; a spent quota or a revoked sign-in does.
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ..config import Settings
from ..puller import store_comment
from . import reporting
from .client import (
    QuotaExceeded,
    YouTubeApiError,
    YouTubeAuthError,
    YouTubeClient,
    YouTubeError,
)

log = logging.getLogger(__name__)

SOURCE = "youtube"
#: pull_cursor stream: when a pull last finished every step.
COMPLETE = "complete"
#: pull_cursor stream: ordinal of the last day whose daily numbers are stored.
DAILY_THROUGH = "daily_through"
FAILED = object()  # one detail query refused; distinct from "no rows"
RETENTION_EVERY_DAYS = 7
WINDOW_DAYS = 180  # one Analytics request never spans more than this
DAILY_METRICS = ("views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,"
                 "likes,comments,shares,subscribersGained,subscribersLost")
_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


@dataclass
class YouTubeReport:
    videos: int = 0
    daily_rows: int = 0
    classified: int = 0
    detailed: int = 0
    #: Reach report files imported this run, and the video-days they stored.
    reach_files: int = 0
    reach_rows: int = 0
    #: The channel's playlists read this run (for the Shows page).
    playlists: int = 0
    #: Comments and replies stored this run.
    comments: int = 0
    #: Videos whose detail Google refused, by id: they do not stop the run.
    skipped: dict[str, str] = field(default_factory=dict)
    #: Why a step stopped the run early, by step.
    stopped: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.stopped


@dataclass
class Video:
    id: int  # content_item.id
    key: str  # the YouTube video id
    published: date | None
    views_now: int | None = None
    views_before: int | None = None
    is_new: bool = False
    kind: str = "video"

    @property
    def changed(self) -> bool:
        """New, or its lifetime views moved since the last snapshot."""
        return self.is_new or (self.views_now or 0) != (self.views_before or 0)


def seconds(duration: str | None) -> int | None:
    """ISO 8601 duration ("PT1M58S") to seconds; None when it cannot be read."""
    found = _DURATION.match(duration or "")
    if not found or not any(found.groups()):
        return None
    days, hours, minutes, secs = (int(g or 0) for g in found.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + secs


def stamp(value: str | None) -> datetime | None:
    """Google's "2026-10-19T15:08:42Z" to naive UTC."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)


def rounded(value: Any, places: int) -> float | None:
    """A number at the precision of the column it goes in (MySQL warns on every extra digit)."""
    return None if value is None else round(float(value), places)


def count(value: Any) -> int | None:
    """A count Google sends as a string; None when it is absent (hidden), never 0."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class YouTubePuller:
    def __init__(self, engine: AsyncEngine, client: YouTubeClient, settings: Settings, *, now: datetime | None = None,
                 reread_from: date | None = None):
        self.engine, self.client, self.settings = engine, client, settings
        #: Re-read the daily numbers from this day on, this run only (``pull youtube --from``): to
        #: fetch rows an older run could not store. The cursor never moves back.
        self.reread_from = reread_from
        self.now = now or datetime.now(UTC).replace(tzinfo=None)
        self.today = self.now.date()
        self.yesterday = self.today - timedelta(days=1)
        self._source_id = 0
        self.account_id = 0
        self.channel_start: date = date(2005, 4, 23)
        self.uploads = ""
        self.videos: dict[str, Video] = {}

    # ---- the run ----------------------------------------------------------

    async def run(self) -> YouTubeReport:
        report = YouTubeReport()
        async with self.engine.begin() as conn:
            self._source_id = await self._source(conn)
        steps = (("channel", self._channel), ("videos", self._videos), ("classify", self._classify),
                 ("daily", self._daily), ("detail", self._detail), ("playlists", self._playlists),
                 ("reach", self._reach), ("comments", self._comments))
        for name, step in steps:
            run_id = await self._start_run(name)
            error, fatal = None, False
            try:
                await step(report)
            except (QuotaExceeded, YouTubeAuthError) as exc:
                # A spent quota or a revoked sign-in would fail every later step the same way.
                error, fatal = str(exc), True
            except YouTubeError as exc:
                error = str(exc)
            except Exception as exc:  # leave a trace in the run row, then let it show
                await self._finish_run(run_id, f"{exc.__class__.__name__}: {exc}")
                raise
            await self._finish_run(run_id, error)
            log.info("YouTube %s: %s", name, f"stopped ({error[:120]})" if error else "done")
            if error:
                report.stopped[name] = error
                log.error("YouTube %s stopped: %s", name, error)
                # Nothing after the channel or the video list can run without them.
                if fatal or name in ("channel", "videos"):
                    break
        if report.ok:
            async with self.engine.begin() as conn:
                await self._save_cursor(conn, COMPLETE, 0)
        return report

    # ---- bookkeeping ------------------------------------------------------

    async def _source(self, conn: AsyncConnection) -> int:
        row = (await conn.execute(text("SELECT id FROM source WHERE name = :n"), {"n": SOURCE})).first()
        if row:
            return row[0]
        return (await conn.execute(text("INSERT INTO source (name, kind) VALUES (:n, 'video') RETURNING id"), {"n": SOURCE})).scalar_one()

    async def _start_run(self, step: str) -> int:
        async with self.engine.begin() as conn:
            return (await conn.execute(
                text("INSERT INTO reading_run (source_id, batch_key, started_at) VALUES (:s, :k, :now) RETURNING id"),
                {"s": self._source_id, "k": f"{step}:{self.now.isoformat()}:{uuid.uuid4().hex[:8]}", "now": self.now},
            )).scalar_one()

    async def _finish_run(self, run_id: int, error: str | None) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("UPDATE reading_run SET finished_at = :now, status = :st, error = :err WHERE id = :id"),
                {"now": datetime.now(UTC).replace(tzinfo=None), "st": "error" if error else "ok",
                 "err": error[:2000] if error else None, "id": run_id},
            )

    async def _cursor(self, conn: AsyncConnection, stream: str) -> int | None:
        row = (await conn.execute(
            text("SELECT after_id FROM pull_cursor WHERE source_id = :s AND stream = :t"),
            {"s": self._source_id, "t": stream},
        )).first()
        return row[0] if row else None

    async def _save_cursor(self, conn: AsyncConnection, stream: str, after_id: int) -> None:
        await conn.execute(
            text(
                "INSERT INTO pull_cursor (source_id, stream, after_id, updated_at) VALUES (:s, :t, :a, :now) "
                "ON CONFLICT (source_id, stream) DO UPDATE SET after_id = GREATEST(pull_cursor.after_id, :a), updated_at = :now"
            ),
            {"s": self._source_id, "t": stream, "a": after_id, "now": self.now},
        )

    async def _report(self, *, top: int | None = None, **params: Any) -> tuple[list[str], list[list[Any]]]:
        """Every row of an Analytics report, page by page; or, with ``top``, just its first rows.

        ``top`` is for the referring-site and search-term reports, which Google limits to
        their top 25 and does not page (the probe asked for 25; asking for 200 got a 500).

        Pages end when one comes back short of the page size. If Google ever capped a page
        below what was asked for, rows past the cap would be missed, so the cap is asked
        for explicitly and the size is one Google already accepted.
        """
        if top is not None:
            body = await self.client.analytics(maxResults=top, ids="channel==MINE", **params)
            return [h["name"] for h in body.get("columnHeaders", [])], body.get("rows") or []
        size = self.settings.youtube_page_size
        heads: list[str] = []
        rows: list[list[Any]] = []
        start = 1
        while True:
            body = await self.client.analytics(startIndex=start, maxResults=size, ids="channel==MINE", **params)
            heads = [h["name"] for h in body.get("columnHeaders", [])] or heads
            page = body.get("rows") or []
            rows += page
            if len(page) < size:
                return heads, rows
            start += len(page)

    # ---- the channel ------------------------------------------------------

    async def _channel(self, report: YouTubeReport) -> None:
        body = await self.client.data("channels", part="id,snippet,statistics,contentDetails", mine="true")
        items = body.get("items") or []
        if not items:
            raise YouTubeError("The signed-in Google account has no YouTube channel.")
        channel = items[0]
        snippet, stats = channel.get("snippet") or {}, channel.get("statistics") or {}
        self.uploads = ((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")
        if not self.uploads:
            raise YouTubeError("The channel has no uploads playlist.")
        started = stamp(snippet.get("publishedAt"))
        if started:
            self.channel_start = started.date()
        key = {"s": self._source_id, "e": channel["id"]}
        async with self.engine.begin() as conn:
            row = (await conn.execute(text("SELECT id FROM account WHERE source_id = :s AND external_id = :e"), key)).first()
            if row:
                self.account_id = row[0]
                await conn.execute(text("UPDATE account SET handle = :h WHERE id = :id"),
                                   {"h": (snippet.get("title") or "")[:255] or None, "id": self.account_id})
            else:
                self.account_id = (await conn.execute(
                    text("INSERT INTO account (source_id, external_id, handle) VALUES (:s, :e, :h) RETURNING id"),
                    {**key, "h": (snippet.get("title") or "")[:255] or None})).scalar_one()
            # A hidden subscriber count is not sent: NULL, never 0.
            subscribers = None if stats.get("hiddenSubscriberCount") else count(stats.get("subscriberCount"))
            await conn.execute(
                text(
                    "INSERT INTO account_snapshot (account_id, taken_at, reading_date, followers, posts_count) "
                    "VALUES (:a, :at, :d, :f, :p) ON CONFLICT (account_id, reading_date) DO UPDATE SET taken_at = :at, followers = :f, posts_count = :p"
                ),
                {"a": self.account_id, "at": self.now, "d": self.today, "f": subscribers, "p": count(stats.get("videoCount"))},
            )

    # ---- the videos -------------------------------------------------------

    async def _upload_ids(self) -> list[str]:
        ids: list[str] = []
        token = None
        while True:
            params = {"part": "contentDetails", "playlistId": self.uploads, "maxResults": 50}
            if token:
                params["pageToken"] = token
            page = await self.client.data("playlistItems", **params)
            ids += [i["contentDetails"]["videoId"] for i in page.get("items", []) if i.get("contentDetails")]
            token = page.get("nextPageToken")
            if not token:
                return list(dict.fromkeys(ids))

    async def _videos(self, report: YouTubeReport) -> None:
        listed = await self._upload_ids()
        details: dict[str, dict[str, Any]] = {}
        for i in range(0, len(listed), 50):
            body = await self.client.data("videos", part="snippet,contentDetails,statistics,status", id=",".join(listed[i:i + 50]))
            details.update({v["id"]: v for v in body.get("items", [])})
        async with self.engine.begin() as conn:
            known = {r[0]: r[1] for r in (await conn.execute(
                text("SELECT external_id, availability FROM content_item WHERE account_id = :a"), {"a": self.account_id})).all()}
        # A video missing from the listing may just be private; only one Google no longer
        # returns at all is gone.
        missing = [k for k, availability in known.items() if k not in details and availability != "removed"]
        for i in range(0, len(missing), 50):
            body = await self.client.data("videos", part="status", id=",".join(missing[i:i + 50]))
            for v in body.get("items", []):
                details[v["id"]] = v
        gone = [k for k in missing if k not in details]

        async with self.engine.begin() as conn:
            for key, v in details.items():
                try:
                    async with conn.begin_nested():
                        await self._video(conn, key, v, is_new=key not in known)
                except DBAPIError as exc:
                    report.skipped[f"{key} (video)"] = str(exc.orig)[:150]
                    log.warning("YouTube video %s not stored: %s", key, exc.orig)
            for key in gone:
                await conn.execute(text("UPDATE content_item SET availability = 'removed' WHERE account_id = :a AND external_id = :e"),
                                   {"a": self.account_id, "e": key})
        report.videos = len(details)

    async def _video(self, conn: AsyncConnection, key: str, v: dict[str, Any], *, is_new: bool) -> None:
        snippet, content = v.get("snippet") or {}, v.get("contentDetails") or {}
        stats, status = v.get("statistics") or {}, v.get("status") or {}
        published = stamp(snippet.get("publishedAt"))
        privacy = status.get("privacyStatus")
        availability = privacy if privacy in ("public", "unlisted", "private") else "public"
        params = {
            "a": self.account_id, "e": key, "title": (snippet.get("title") or "")[:500] or None,
            "url": f"https://www.youtube.com/watch?v={key}", "pub": published, "dur": seconds(content.get("duration")),
            "avail": availability,
        }
        # `kind` is only written on insert: the classify step owns it afterwards.
        await conn.execute(text(
            "INSERT INTO content_item (account_id, kind, external_id, title, url, published_at, duration_seconds, availability, origin) "
            "VALUES (:a, 'video', :e, :title, :url, :pub, :dur, :avail, 'manual') "
            "ON CONFLICT (account_id, external_id) DO UPDATE SET title = :title, url = :url, published_at = :pub, duration_seconds = :dur, availability = :avail"
        ), params)
        row = (await conn.execute(text("SELECT id, kind FROM content_item WHERE account_id = :a AND external_id = :e"), params)).one()
        item_id, kind = row
        views = count(stats.get("viewCount"))
        before = (await conn.execute(text(
            "SELECT views FROM item_snapshot WHERE content_item_id = :i AND source_ref LIKE :pattern "
            "AND source_ref <> :today ORDER BY taken_at DESC, id DESC LIMIT 1"
        ), {"i": item_id, "pattern": "youtube:stats:%", "today": self._stats_ref(key)})).first()
        self.videos[key] = Video(id=item_id, key=key, published=published.date() if published else None,
                                 views_now=views, views_before=before[0] if before else None,
                                 is_new=is_new or before is None, kind=kind)
        await conn.execute(text(
            "INSERT INTO item_snapshot (content_item_id, taken_at, basis, source_ref, views, likes, comments) "
            "VALUES (:i, :at, 'cumulative', :ref, :views, :likes, :comments) "
            "ON CONFLICT (source_ref) DO UPDATE SET taken_at = :at, views = :views, likes = :likes, comments = :comments"
        ), {"i": item_id, "at": self.now, "ref": self._stats_ref(key), "views": views,
            "likes": count(stats.get("likeCount")), "comments": count(stats.get("commentCount"))})
        description = snippet.get("description")
        for kind_name, body in (("title", snippet.get("title")), ("description", description)):
            if body:
                await conn.execute(text(
                    "INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) "
                    "VALUES (:i, :k, :b, :h, :now) ON CONFLICT DO NOTHING"
                ), {"i": item_id, "k": kind_name, "b": body, "h": hashlib.sha256(body.encode()).hexdigest(), "now": self.now})

    def _stats_ref(self, key: str) -> str:
        return f"youtube:stats:{key}:{self.today.isoformat()}"

    # ---- Shorts -----------------------------------------------------------

    async def _classify(self, report: YouTubeReport) -> None:
        todo = [v for v in self.videos.values() if v.changed and (v.views_now or 0) > 0]
        size = self.settings.youtube_batch_size
        for i in range(0, len(todo), size):
            batch = todo[i:i + size]
            heads, rows = await self._report(
                startDate=self.channel_start.isoformat(), endDate=self.yesterday.isoformat(),
                dimensions="video,creatorContentType", metrics="views", sort="-views",
                filters="video==" + ",".join(v.key for v in batch))
            by_video: dict[str, dict[str, int]] = {}
            for row in rows:
                data = dict(zip(heads, row, strict=False))
                by_video.setdefault(str(data["video"]), {})[str(data["creatorContentType"])] = int(data.get("views") or 0)
            async with self.engine.begin() as conn:
                for key, types in by_video.items():
                    video = self.videos.get(key)
                    if video is None:
                        continue
                    # One type per video; if Google ever splits it, the one with the views wins. Any
                    # live-stream views make it a live stream: an archived stream still has replay
                    # views as video on demand, and those must not hide that it was live.
                    lowered = {str(t).lower(): n for t, n in types.items()}
                    best = max(types, key=lambda t: types[t])
                    if lowered.get("livestream", 0) > 0:
                        kind = "live"
                    else:
                        kind = "short" if best == "shorts" else "video"
                    if kind != video.kind:
                        await conn.execute(text("UPDATE content_item SET kind = :k WHERE id = :i"), {"k": kind, "i": video.id})
                        video.kind = kind
                    report.classified += 1

    # ---- daily numbers ----------------------------------------------------

    async def _rows(self, **params: Any) -> list[list[Any]]:
        """Just the rows of a report (the detail queries do not need the column names)."""
        return (await self._report(**params))[1]

    async def _daily(self, report: YouTubeReport) -> None:
        async with self.engine.connect() as conn:
            through = await self._cursor(conn, DAILY_THROUGH)
        start = (date.fromordinal(through) - timedelta(days=self.settings.youtube_reread_days - 1)) if through else self.channel_start
        if self.reread_from:
            start = min(start, self.reread_from)
        start = max(start, self.channel_start)
        if start > self.yesterday:
            return
        ids = [v.key for v in self.videos.values()]
        size = self.settings.youtube_batch_size
        window_start = start
        contiguous = True  # the cursor only moves over windows with no gaps
        while window_start <= self.yesterday:
            window_end = min(window_start + timedelta(days=WINDOW_DAYS - 1), self.yesterday)
            gap = False
            for i in range(0, len(ids), size):
                heads, rows, skipped = await self._daily_batch(ids[i:i + size], window_start, window_end)
                gap = gap or bool(skipped)
                for key, why in skipped.items():
                    report.skipped[f"{key} (daily)"] = why
                async with self.engine.begin() as conn:
                    for row in rows:
                        data = dict(zip(heads, row, strict=False))
                        try:
                            async with conn.begin_nested():
                                stored = await self._daily_row(conn, data)
                        except DBAPIError as exc:
                            # A value the database refuses is that row's problem, not the run's. It is
                            # named; it does not hold the cursor back, or the same row would block the
                            # backfill for ever.
                            report.skipped[f"{data.get('video')} {data.get('day')} (daily row)"] = str(exc.orig)[:150]
                            log.warning("YouTube daily row %s %s not stored: %s (Google sent %s)", data.get("video"),
                                        data.get("day"), exc.orig, data)
                            continue
                        report.daily_rows += int(bool(stored))
            log.info("YouTube daily numbers: %s to %s read (%d rows so far)", window_start, window_end, report.daily_rows)
            contiguous = contiguous and not gap
            if contiguous:
                async with self.engine.begin() as conn:
                    await self._save_cursor(conn, DAILY_THROUGH, window_end.toordinal())
            window_start = window_end + timedelta(days=1)

    async def _daily_batch(self, ids: list[str], start: date, end: date) -> tuple[list[str], list[list[Any]], dict[str, str]]:
        """One batch's daily rows. If Google keeps answering a server error, halve the batch until
        the video it cannot do is alone, and leave only that video out (named, so it is visible)."""
        try:
            heads, rows = await self._report(startDate=start.isoformat(), endDate=end.isoformat(), dimensions="video,day",
                                             metrics=DAILY_METRICS, sort="day", filters="video==" + ",".join(ids))
            return heads, rows, {}
        except YouTubeApiError as exc:
            if isinstance(exc, QuotaExceeded) or exc.status < 500:
                raise
            if len(ids) == 1:
                log.warning("YouTube daily numbers for %s skipped: %s", ids[0], exc)
                return [], [], {ids[0]: f"{start}..{end}: HTTP {exc.status} {exc.reason}"}
            mid = len(ids) // 2
            h1, r1, s1 = await self._daily_batch(ids[:mid], start, end)
            h2, r2, s2 = await self._daily_batch(ids[mid:], start, end)
            return (h1 or h2), r1 + r2, {**s1, **s2}

    async def _daily_row(self, conn: AsyncConnection, r: dict[str, Any]) -> bool:
        video = self.videos.get(str(r.get("video")))
        if video is None:
            return False  # a video the listing did not show (private, say); not ours to guess at
        # Google sends the day as text; asyncpg binds a date column only from a date.
        day = date.fromisoformat(str(r["day"]))

        def num(name: str) -> int | None:
            value = r.get(name)
            return None if value is None else int(round(float(value)))

        key = {"i": video.id, "d": day}
        await conn.execute(text(
            "INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, basis, views, likes, comments, shares) "
            "VALUES (:i, :at, :d, 'daily', :views, :likes, :comments, :shares) "
            "ON CONFLICT (content_item_id, reading_date) DO UPDATE SET taken_at = :at, basis = 'daily', views = :views, likes = :likes, comments = :comments, shares = :shares"
        ), {**key, "at": self.now, "views": num("views"), "likes": num("likes"), "comments": num("comments"), "shares": num("shares")})
        snapshot_id = (await conn.execute(text(
            "SELECT id FROM item_snapshot WHERE content_item_id = :i AND reading_date = :d"), key)).scalar_one()
        await conn.execute(text(
            "INSERT INTO youtube_item_snapshot (item_snapshot_id, watch_time_minutes, average_view_duration, average_view_percentage, "
            "subscribers_gained, subscribers_lost) VALUES (:s, :w, :dur, :pct, :g, :l) "
            "ON CONFLICT (item_snapshot_id) DO UPDATE SET watch_time_minutes = :w, average_view_duration = :dur, average_view_percentage = :pct, "
            "subscribers_gained = :g, subscribers_lost = :l"
        ), {"s": snapshot_id, "w": rounded(r.get("estimatedMinutesWatched"), 2), "dur": num("averageViewDuration"),
            "pct": rounded(r.get("averageViewPercentage"), 2), "g": num("subscribersGained"), "l": num("subscribersLost")})
        return True

    # ---- where views came from, search terms, retention --------------------

    async def _detail_candidates(self) -> list[Video]:
        async with self.engine.connect() as conn:
            seen = {r[0] for r in (await conn.execute(text(
                "SELECT DISTINCT s.content_item_id FROM traffic_snapshot t JOIN item_snapshot s ON s.id = t.item_snapshot_id "
                "JOIN content_item c ON c.id = s.content_item_id WHERE c.account_id = :a"), {"a": self.account_id})).all()}
        withViews = [v for v in self.videos.values() if (v.views_now or 0) > 0]
        # Videos whose views moved first (the biggest movers first), then ones never looked at.
        moved = sorted((v for v in withViews if v.changed and v.views_before is not None),
                       key=lambda v: (v.views_now or 0) - (v.views_before or 0), reverse=True)
        fresh = sorted((v for v in withViews if v.id not in seen and v not in moved), key=lambda v: v.views_now or 0, reverse=True)
        return (moved + fresh)[: self.settings.youtube_detail_max]

    async def _detail(self, report: YouTubeReport) -> None:
        candidates = await self._detail_candidates()
        log.info("YouTube detail: %d videos to look at", len(candidates))
        for n, video in enumerate(candidates, 1):
            if n % 10 == 0:
                log.info("YouTube detail: %d of %d", n, len(candidates))
            try:
                await self._detail_one(video, report)
            except DBAPIError as exc:
                report.skipped[f"{video.key} (detail)"] = str(exc.orig)[:150]
                log.warning("YouTube detail for %s not stored: %s", video.key, exc.orig)

    async def _detail_one(self, video: Video, report: YouTubeReport) -> None:
        start = max(video.published or self.channel_start, self.channel_start)
        if start > self.yesterday:
            return  # published today: nothing is reported yet
        window = {"startDate": start.isoformat(), "endDate": self.yesterday.isoformat()}
        only = f"video=={video.key}"
        failures: list[str] = []

        async def attempt(name: str, call):
            """One query's rows, or FAILED: a refused query must not cost the video its other data."""
            try:
                return await call
            except QuotaExceeded:
                raise
            except YouTubeApiError as exc:
                failures.append(f"{name}: HTTP {exc.status} {exc.reason}")
                log.warning("YouTube %s for %s skipped: %s", name, video.key, exc)
                return FAILED

        types = await attempt("sources", self._rows(**window, dimensions="insightTrafficSourceType",
                                                      metrics="views,estimatedMinutesWatched", filters=only, sort="-views"))
        sites = await attempt("referrers", self._rows(**window, dimensions="insightTrafficSourceDetail", top=25,
                                                        metrics="views,estimatedMinutesWatched",
                                                        filters=f"{only};insightTrafficSourceType==EXT_URL", sort="-views"))
        terms = await attempt("searches", self._rows(**window, dimensions="insightTrafficSourceDetail", top=25, metrics="views",
                                                       filters=f"{only};insightTrafficSourceType==YT_SEARCH", sort="-views"))
        curve = await attempt("retention", self._retention_if_due(video, window, only))
        results = [types, sites, terms, curve]
        if all(r is FAILED for r in results):
            report.skipped[video.key] = "; ".join(failures)
            return

        async with self.engine.begin() as conn:
            sid = (await conn.execute(text("SELECT id FROM item_snapshot WHERE content_item_id = :i AND source_ref = :r"),
                                      {"i": video.id, "r": self._stats_ref(video.key)})).scalar_one()
            traffic: list[tuple[str, str, Any, Any]] = []
            # Only what was read this time is replaced; what failed keeps its last good rows.
            if types is not FAILED:
                await conn.execute(text("DELETE FROM traffic_snapshot WHERE item_snapshot_id = :s AND referrer = ''"), {"s": sid})
                traffic += [(str(t[0]), "", t[1], t[2]) for t in types]
            if sites is not FAILED:
                await conn.execute(text("DELETE FROM traffic_snapshot WHERE item_snapshot_id = :s AND source_type = 'EXT_URL'"), {"s": sid})
                traffic += [("EXT_URL", str(s[0])[:255], s[1], s[2]) for s in sites]
            for kind, referrer, views, minutes in traffic:
                await conn.execute(text(
                    "INSERT INTO traffic_snapshot (item_snapshot_id, source_type, referrer, views, watch_time_minutes) "
                    "VALUES (:s, :k, :r, :v, :m) ON CONFLICT (item_snapshot_id, source_type, referrer) DO UPDATE SET views = traffic_snapshot.views + :v, watch_time_minutes = traffic_snapshot.watch_time_minutes + :m"
                ), {"s": sid, "k": kind[:50], "r": referrer, "v": views, "m": rounded(minutes, 2)})
            if terms is not FAILED:
                await conn.execute(text("DELETE FROM search_term_snapshot WHERE item_snapshot_id = :s"), {"s": sid})
                for term, views in terms:
                    await conn.execute(text(
                        "INSERT INTO search_term_snapshot (item_snapshot_id, term, views) VALUES (:s, :t, :v) "
                        "ON CONFLICT (item_snapshot_id, term) DO UPDATE SET views = search_term_snapshot.views + :v"), {"s": sid, "t": str(term)[:255], "v": views})
            if curve is not FAILED and curve is not None:
                await conn.execute(text("DELETE FROM youtube_retention_point WHERE item_snapshot_id = :s"), {"s": sid})
                for ratio, watch, relative in curve:
                    await conn.execute(text(
                        "INSERT INTO youtube_retention_point (item_snapshot_id, elapsed_ratio, audience_watch_ratio, "
                        "relative_retention_performance) VALUES (:s, :e, :w, :r) ON CONFLICT (item_snapshot_id, elapsed_ratio) DO UPDATE SET "
                        "audience_watch_ratio = :w, relative_retention_performance = :r"
                    ), {"s": sid, "e": Decimal(str(round(float(ratio), 2))), "w": rounded(watch, 5), "r": rounded(relative, 5)})
        if failures:
            report.skipped[video.key] = "; ".join(failures)
        report.detailed += 1

    async def _retention_if_due(self, video: Video, window: dict[str, str], only: str) -> list[list[Any]] | None:
        """The retention curve, if this video has none or its last one is a week old."""
        async with self.engine.connect() as conn:
            last = (await conn.execute(text(
                "SELECT MAX(s.taken_at) FROM youtube_retention_point r JOIN item_snapshot s ON s.id = r.item_snapshot_id "
                "WHERE s.content_item_id = :i"), {"i": video.id})).scalar_one()
        if last is not None and last > self.now - timedelta(days=RETENTION_EVERY_DAYS):
            return None
        _, rows = await self._report(**window, dimensions="elapsedVideoTimeRatio",
                                     metrics="audienceWatchRatio,relativeRetentionPerformance",
                                     filters=f"{only};audienceType==ORGANIC", sort="elapsedVideoTimeRatio")
        return rows or None

    # ---- playlists (which show a video belongs to) ------------------------

    async def _playlists(self, report: YouTubeReport) -> None:
        """Every playlist of the channel and its videos, replaced each run. Like the reach report,
        never stops the pull: shows are a label, and a refusal here must not repeat the pull hourly."""
        try:
            lists = await self._pages("playlists", part="snippet,contentDetails", mine="true", maxResults=50)
            members: dict[str, list[str]] = {}
            for pl in lists:
                items = await self._pages("playlistItems", part="contentDetails", playlistId=pl["id"], maxResults=50)
                members[pl["id"]] = [i["contentDetails"]["videoId"] for i in items if i.get("contentDetails", {}).get("videoId")]
        except (QuotaExceeded, YouTubeAuthError):
            raise
        except YouTubeError as exc:
            report.skipped["playlists"] = str(exc)[:300]
            log.warning("YouTube playlists skipped: %s", exc)
            return
        async with self.engine.begin() as conn:
            for pl in lists:
                snippet = pl.get("snippet") or {}
                await conn.execute(text(
                    "INSERT INTO youtube_playlist (id, account_id, title, item_count, updated_at) VALUES (:id, :a, :t, :n, :now) "
                    "ON CONFLICT (id) DO UPDATE SET title = :t, item_count = :n, updated_at = :now"),
                    {"id": pl["id"], "a": self.account_id, "t": (snippet.get("title") or "")[:255] or None,
                     "n": count((pl.get("contentDetails") or {}).get("itemCount")), "now": self.now})
                await conn.execute(text("DELETE FROM youtube_playlist_item WHERE playlist_id = :p"), {"p": pl["id"]})
                for key in dict.fromkeys(members[pl["id"]]):
                    video = self.videos.get(key)
                    if video is not None:  # a video of another channel, or private: not ours to list
                        await conn.execute(text("INSERT INTO youtube_playlist_item (playlist_id, content_item_id) VALUES (:p, :i)"),
                                           {"p": pl["id"], "i": video.id})
            gone = [r[0] for r in (await conn.execute(text("SELECT id FROM youtube_playlist WHERE account_id = :a"),
                                                      {"a": self.account_id})).all() if r[0] not in members]
            for playlist_id in gone:
                await conn.execute(text("DELETE FROM youtube_playlist WHERE id = :p"), {"p": playlist_id})
        report.playlists = len(lists)

    async def _pages(self, path: str, **params: Any) -> list[dict[str, Any]]:
        """Every item of a paged Data API list."""
        out: list[dict[str, Any]] = []
        token = None
        while True:
            body = await self.client.data(path, **params, **({"pageToken": token} if token else {}))
            out += body.get("items") or []
            token = body.get("nextPageToken")
            if not token:
                return out

    # ---- thumbnail impressions and click-through (the Reporting API) ------

    async def _reach(self, report: YouTubeReport) -> None:
        """Never stops the pull: a reach report Google will not give (or a file it cannot be read
        from) would otherwise leave the day unfinished, and the whole pull would repeat every hour."""
        try:
            await self._reach_files(report)
        except (QuotaExceeded, YouTubeAuthError):
            raise
        except YouTubeError as exc:
            report.skipped["reach"] = str(exc)[:300]
            log.warning("YouTube reach skipped: %s", exc)

    async def _reach_files(self, report: YouTubeReport) -> None:
        async with self.engine.connect() as conn:
            job_id = (await conn.execute(text("SELECT job_id FROM youtube_report_job WHERE report_type_id = :t"),
                                         {"t": reporting.REACH_REPORT})).scalar()
        if job_id is None:
            job_id, made = await reporting.ensure_job(self.client)
            async with self.engine.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO youtube_report_job (report_type_id, job_id, created_at) VALUES (:t, :j, :now) "
                    "ON CONFLICT (report_type_id) DO UPDATE SET job_id = :j"), {"t": reporting.REACH_REPORT, "j": job_id, "now": self.now})
            if made:
                log.info("YouTube reach: asked Google for the daily reach report; the first arrives within a day or two")
        async with self.engine.connect() as conn:
            done = {r[0] for r in (await conn.execute(text("SELECT report_id FROM youtube_report_file WHERE job_id = :j"),
                                                      {"j": job_id})).all()}
        for f in await reporting.list_reports(self.client, job_id):
            if not f.get("id") or f["id"] in done or not f.get("downloadUrl"):
                continue
            try:
                rows = reporting.parse_reach(await self.client.download(f["downloadUrl"]))
            except (QuotaExceeded, YouTubeAuthError):
                raise
            except YouTubeError as exc:
                # Left unmarked, so the next run reads it again; the other files go on.
                report.skipped[f"reach file {f['id']}"] = str(exc)[:300]
                log.warning("YouTube reach file %s not read: %s", f["id"], exc)
                continue
            stored = 0
            async with self.engine.begin() as conn:
                for (key, day), reach in rows.items():
                    video = self.videos.get(key)
                    if video is None:
                        continue  # not in the listing (private, say), as for the daily numbers
                    try:
                        async with conn.begin_nested():
                            await self._reach_row(conn, video.id, day, reach)
                    except DBAPIError as exc:
                        report.skipped[f"{key} {day} (reach)"] = str(exc.orig)[:150]
                        continue
                    stored += 1
                await conn.execute(text(
                    "INSERT INTO youtube_report_file (report_id, job_id, start_time, create_time, imported_at, rows_stored) "
                    "VALUES (:r, :j, :s, :c, :now, :n)"),
                    {"r": f["id"], "j": job_id, "s": reporting.started(f.get("startTime")),
                     "c": reporting.started(f.get("createTime")), "now": self.now, "n": stored})
            report.reach_files += 1
            report.reach_rows += stored
        log.info("YouTube reach: %d report files, %d video-days", report.reach_files, report.reach_rows)

    async def _reach_row(self, conn: AsyncConnection, item_id: int, day: date, reach: reporting.Reach) -> None:
        """Onto the video's daily row; made if Google reported impressions on a day without views
        (``views`` stays NULL there, which is how such a row is told from an Analytics day)."""
        key = {"i": item_id, "d": day}
        await conn.execute(text(
            "INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, basis, impressions) "
            "VALUES (:i, :at, :d, 'daily', :imp) ON CONFLICT (content_item_id, reading_date) DO UPDATE SET impressions = :imp"),
            {**key, "at": self.now, "imp": reach.impressions})
        snapshot_id = (await conn.execute(text(
            "SELECT id FROM item_snapshot WHERE content_item_id = :i AND reading_date = :d"), key)).scalar_one()
        await conn.execute(text(
            "INSERT INTO youtube_item_snapshot (item_snapshot_id, impressions_ctr) VALUES (:s, :c) "
            "ON CONFLICT (item_snapshot_id) DO UPDATE SET impressions_ctr = :c"), {"s": snapshot_id, "c": rounded(reach.ctr, 6)})

    # ---- comments ---------------------------------------------------------

    async def _comments(self, report: YouTubeReport) -> None:
        """Comment threads on every video of the channel, newest first, with the replies each
        thread carries. The first run goes back ``youtube_comments_first_days``; later runs stop
        a couple of days before the newest comment already stored, so a late arrival is caught and
        nothing older is asked again. Never stops the pull, like ``reach``."""
        try:
            await self._comment_pages(report)
        except (QuotaExceeded, YouTubeAuthError):
            raise
        except YouTubeError as exc:
            report.skipped["comments"] = str(exc)[:300]
            log.warning("YouTube comments skipped: %s", exc)

    async def _comment_pages(self, report: YouTubeReport) -> None:
        async with self.engine.connect() as conn:
            channel = (await conn.execute(text("SELECT external_id FROM account WHERE id = :a"), {"a": self.account_id})).scalar()
            newest = (await conn.execute(text(
                "SELECT MAX(m.published_at) FROM content_comment m JOIN content_item c ON c.id = m.content_item_id "
                "WHERE c.account_id = :a"), {"a": self.account_id})).scalar()
        cutoff = (newest - timedelta(days=2)) if newest else self.now - timedelta(days=self.settings.youtube_comments_first_days)
        params: dict[str, Any] = {"part": "snippet,replies", "allThreadsRelatedToChannelId": channel, "order": "time",
                                  "maxResults": 100, "textFormat": "plainText"}
        for _ in range(self.settings.youtube_comment_pages):
            body = await self.client.data("commentThreads", **params)
            older = False
            async with self.engine.begin() as conn:
                for thread in body.get("items") or []:
                    snippet = thread.get("snippet") or {}
                    video = self.videos.get(str(snippet.get("videoId")))
                    top = snippet.get("topLevelComment") or {}
                    when = stamp((top.get("snippet") or {}).get("publishedAt"))
                    if when is not None and when < cutoff:
                        older = True
                        break
                    if video is None:
                        continue  # a video not in the listing (private, say), as for the numbers
                    comments = [(top, None)] + [(r, top.get("id")) for r in (thread.get("replies") or {}).get("comments") or []]
                    for comment, parent in comments:
                        try:
                            async with conn.begin_nested():
                                await store_comment(conn, video.id, self._comment_values(comment, parent, channel))
                            report.comments += 1
                        except DBAPIError as exc:
                            report.skipped[f"{comment.get('id')} (comment)"] = str(exc.orig)[:150]
            params["pageToken"] = body.get("nextPageToken")
            if older or not params["pageToken"]:
                break
        log.info("YouTube comments: %d stored", report.comments)

    def _comment_values(self, comment: dict[str, Any], parent: str | None, channel: str | None) -> dict[str, Any]:
        s = comment.get("snippet") or {}
        author = (s.get("authorChannelId") or {}).get("value")
        name = s.get("authorDisplayName") or None
        return {
            "ext": str(comment.get("id"))[:255], "parent": parent and str(parent)[:255],
            # A YouTube handle is the display name ("@someone"); the channel id is kept nowhere.
            "handle": name and str(name)[:255], "name": name and str(name)[:255],
            "body": s.get("textOriginal") or s.get("textDisplay"), "at": stamp(s.get("publishedAt")),
            "likes": count(s.get("likeCount")), "own": bool(channel) and author == channel, "fetched": self.now,
        }

