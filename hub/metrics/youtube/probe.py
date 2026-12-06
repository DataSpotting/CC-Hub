"""Ask Google, with the real account, which report shapes work -- and say what came back.

Written because the Analytics API's rules (which dimensions combine, whether
every video's daily numbers come in one request, how a Short is told apart)
could not be checked from where this was built. Run it once against the real
channel and send the printout back; the pull is then built on those answers.

``python -m cypher_metrics.youtube.probe`` (or cypher-metrics-youtube-probe); add ``2``, ``3 <video id>``
or ``4`` for the later rounds (4: engaged views and who watches, on which device, from where), or ``5``
for the Reporting API's reach report (which report types the channel has, the job the pull made, and
the first rows of the newest file), or ``6`` for comments (whether the read-only sign-in may list the
channel's comment threads, and what one looks like). It only reads. The printout holds video ids, short titles and counts -- no token,
no secret -- and is meant to be pasted into a chat.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ..config import Settings, get_settings
from .client import QuotaExceeded, YouTubeApiError, YouTubeClient, YouTubeError

METRICS = "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,likes,comments,shares,subscribersGained,subscribersLost"
MAX_ROWS_SHOWN = 3


def _clip(value: Any, width: int = 40) -> Any:
    return value[:width] + "…" if isinstance(value, str) and len(value) > width else value


async def _case(out: list[str], name: str, why: str, call) -> dict[str, Any] | None:
    out.append(f"\n## {name}\n   ({why})")
    try:
        body = await call
    except QuotaExceeded as exc:
        out.append(f"   QUOTA EXCEEDED: {exc}")
        return None
    except YouTubeApiError as exc:
        out.append(f"   REFUSED: HTTP {exc.status} {exc.reason}: {exc.message}")
        return None
    except YouTubeError as exc:
        out.append(f"   FAILED: {exc}")
        return None
    heads = [h.get("name") for h in body.get("columnHeaders", [])]
    rows = body.get("rows")
    if heads:
        out.append(f"   OK  columns: {', '.join(map(str, heads))}")
        out.append(f"   rows returned: {len(rows or [])}")
        for row in (rows or [])[:MAX_ROWS_SHOWN]:
            out.append("   " + ", ".join(str(_clip(v)) for v in row))
    else:
        out.append(f"   OK  keys: {', '.join(sorted(body))}")
    return body


async def run_probe(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, today: datetime | None = None,
                    round_no: int = 1) -> str:
    today = today or datetime.now(UTC)
    end = (today - timedelta(days=3)).date()  # the newest days are not final yet
    start, long_start = end - timedelta(days=6), end - timedelta(days=89)
    dates = {"startDate": start.isoformat(), "endDate": end.isoformat()}
    out = [f"YouTube probe round {round_no}, {today:%Y-%m-%d %H:%M} UTC, report window {start} to {end}"]

    async with YouTubeClient(settings, transport=transport) as yt:
        mine = await _case(out, "channels.list (mine)", "who we are signed in as",
                           yt.data("channels", part="id,snippet,statistics,contentDetails", mine="true"))
        channel = ((mine or {}).get("items") or [{}])[0]
        uploads = ((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
        if channel:
            stats = channel.get("statistics") or {}
            out.append(f"   channel: {_clip((channel.get('snippet') or {}).get('title'))} id={channel.get('id')} "
                       f"videos={stats.get('videoCount')} subscribers={stats.get('subscriberCount')} "
                       f"(hidden={stats.get('hiddenSubscriberCount')}) views={stats.get('viewCount')}")
        if not uploads:
            out.append("\nNo uploads playlist found; stopping here.")
            return "\n".join(out)

        listing = await _case(out, "playlistItems.list (uploads)", "how the channel's videos are listed",
                              yt.data("playlistItems", part="contentDetails,status", playlistId=uploads, maxResults=10))
        ids = [i["contentDetails"]["videoId"] for i in (listing or {}).get("items", []) if i.get("contentDetails")]
        if round_no in (2, 4):
            ids = await _all_ids(yt, uploads, limit=200)
            out.append(f"   (collected {len(ids)} video ids for the batch tests)")
        details = await _case(out, "videos.list", "duration, privacy and whether anything marks a Short",
                              yt.data("videos", part="snippet,contentDetails,status,liveStreamingDetails", id=",".join(ids[:10]))) if ids else None
        for item in (details or {}).get("items", [])[:10]:
            sn, cd, st = item.get("snippet") or {}, item.get("contentDetails") or {}, item.get("status") or {}
            out.append(f"   {item.get('id')} {cd.get('duration')} {st.get('privacyStatus')} "
                       f"live={sn.get('liveBroadcastContent')} published={sn.get('publishedAt')} \"{_clip(sn.get('title'), 30)}\"")

        # An older video, so its numbers have settled.
        older = [i for i in (details or {}).get("items", []) if (i.get("snippet") or {}).get("publishedAt", "9") < start.isoformat()]
        vid = (older or (details or {}).get("items") or [{}])[0].get("id")
        two = ",".join(i["id"] for i in ((older or (details or {}).get("items") or []))[:2])
        if not vid:
            out.append("\nNo videos to test the video reports with; stopping here.")
            return "\n".join(out)
        out.append(f"\n(video reports below use {vid})")

        def q(**params):
            return yt.analytics(ids="channel==MINE", **{**dates, **params})

        if round_no == 2:
            await _round_two(out, yt, ids, vid, two, dates, long_start, end)
            out.append("\nDone. Nothing was written anywhere.")
            return "\n".join(out)
        if round_no == 4:
            await _round_four(out, yt, ids, two, long_start, end)
            out.append("\nDone. Nothing was written anywhere.")
            return "\n".join(out)

        await _case(out, "A. channel totals by day", "the simplest daily report", q(dimensions="day", metrics=METRICS, sort="day"))
        await _case(out, "B. every video, by day, no filter", "can all videos' daily numbers come in one request?",
                    q(dimensions="video,day", metrics=METRICS, sort="-views", maxResults=200))
        await _case(out, "C. one video by day", "the fallback: one request per video",
                    q(dimensions="day", metrics=METRICS, filters=f"video=={vid}", sort="day"))
        await _case(out, "D. two videos by video,day", "several videos in one request",
                    q(dimensions="video,day", metrics=METRICS, filters=f"video=={two}", sort="day"))
        await _case(out, "E. content type totals", "does creatorContentType exist, and what are its values?",
                    q(dimensions="creatorContentType", metrics="views"))
        await _case(out, "F. content type per video", "can a Short be told apart per video?",
                    q(dimensions="video,creatorContentType", metrics="views", sort="-views", maxResults=200))
        await _case(out, "G. traffic source types for one video", "where views came from",
                    q(dimensions="insightTrafficSourceType", metrics="views,estimatedMinutesWatched", filters=f"video=={vid}", sort="-views"))
        await _case(out, "H. referring sites for one video", "attribution by outside site",
                    q(dimensions="insightTrafficSourceDetail", metrics="views,estimatedMinutesWatched",
                      filters=f"video=={vid};insightTrafficSourceType==EXT_URL", sort="-views", maxResults=25))
        await _case(out, "I. referring sites by day", "can the site report be split by day?",
                    q(dimensions="day,insightTrafficSourceDetail", metrics="views",
                      filters=f"video=={vid};insightTrafficSourceType==EXT_URL", sort="day"))
        await _case(out, "J. search terms for one video", "what people searched for",
                    q(dimensions="insightTrafficSourceDetail", metrics="views",
                      filters=f"video=={vid};insightTrafficSourceType==YT_SEARCH", sort="-views", maxResults=25))
        await _case(out, "K. 90 days of channel totals by day", "how far back one request can go",
                    yt.analytics(ids="channel==MINE", startDate=long_start.isoformat(), endDate=end.isoformat(),
                                 dimensions="day", metrics="views", sort="day"))
    out.append("\nDone. Nothing was written anywhere.")
    return "\n".join(out)


async def run_diagnosis(settings: Settings, video_id: str = "", *, transport: httpx.AsyncBaseTransport | None = None,
                        today: datetime | None = None) -> str:
    """Round 3: run each detail query for ONE video several ways, to see which shape Google refuses.

    Built because the first real pull skipped most videos with HTTP 500 FIELD_UNKNOWN_VALUE and its
    log did not say which query. Pass a video that was skipped (its id is in the pull's log).
    """
    today = today or datetime.now(UTC)
    end = (today - timedelta(days=1)).date()
    out = [f"YouTube probe round 3 (diagnosis), {today:%Y-%m-%d %H:%M} UTC"]
    async with YouTubeClient(settings, transport=transport) as yt:
        mine = await yt.data("channels", part="snippet,contentDetails", mine="true")
        channel = ((mine.get("items") or [{}])[0])
        uploads = ((channel.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
        started = (channel.get("snippet") or {}).get("publishedAt", "2005-04-23")[:10]
        if not video_id:
            ids = await _all_ids(yt, uploads, limit=50) if uploads else []
            video_id = ids[0] if ids else ""
        if not video_id:
            return "\n".join(out + ["No video to test."])
        info = (await yt.data("videos", part="snippet,statistics", id=video_id)).get("items") or [{}]
        published = ((info[0].get("snippet") or {}).get("publishedAt") or started)[:10]
        views = (info[0].get("statistics") or {}).get("viewCount")
        out.append(f"video {video_id} published {published}, views {views}; windows end {end}")
        life = {"startDate": published, "endDate": end.isoformat()}
        recent = {"startDate": (end - timedelta(days=89)).isoformat(), "endDate": end.isoformat()}
        only = f"video=={video_id}"

        def q(window, **params):
            return yt.analytics(ids="channel==MINE", **{**window, **params})

        for size in (None, 25, 200):
            extra = {} if size is None else {"maxResults": size}
            label = "no maxResults" if size is None else f"maxResults={size}"
            await _case(out, f"1. traffic source types, lifetime, {label}", "the sources query",
                        q(life, dimensions="insightTrafficSourceType", metrics="views,estimatedMinutesWatched", filters=only, sort="-views", **extra))
            await _case(out, f"2. referring sites, lifetime, {label}", "the referrers query",
                        q(life, dimensions="insightTrafficSourceDetail", metrics="views,estimatedMinutesWatched",
                          filters=f"{only};insightTrafficSourceType==EXT_URL", sort="-views", **extra))
            await _case(out, f"3. search terms, lifetime, {label}", "the searches query",
                        q(life, dimensions="insightTrafficSourceDetail", metrics="views",
                          filters=f"{only};insightTrafficSourceType==YT_SEARCH", sort="-views", **extra))
        await _case(out, "4a. retention, lifetime", "the retention query as the pull sends it",
                    q(life, dimensions="elapsedVideoTimeRatio", metrics="audienceWatchRatio,relativeRetentionPerformance",
                      filters=f"{only};audienceType==ORGANIC", sort="elapsedVideoTimeRatio"))
        await _case(out, "4b. retention, last 90 days", "the shape that worked in round 2",
                    q(recent, dimensions="elapsedVideoTimeRatio", metrics="audienceWatchRatio,relativeRetentionPerformance",
                      filters=f"{only};audienceType==ORGANIC", sort="elapsedVideoTimeRatio"))
        await _case(out, "5. sources, last 90 days (the shape that worked in round 1)", "does the window length matter?",
                    q(recent, dimensions="insightTrafficSourceType", metrics="views,estimatedMinutesWatched", filters=only, sort="-views"))
        await _case(out, "6. daily numbers, lifetime, this one video", "the daily query for a single video",
                    q(life, dimensions="video,day", metrics=METRICS, filters=only, sort="day"))
    out.append("\nDone. Nothing was written anywhere.")
    return "\n".join(out)


async def _all_ids(yt: YouTubeClient, uploads: str, limit: int) -> list[str]:
    ids: list[str] = []
    token = None
    while len(ids) < limit:
        params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
        if token:
            params["pageToken"] = token
        try:
            page = await yt.data("playlistItems", **params)
        except YouTubeError:
            break
        ids += [i["contentDetails"]["videoId"] for i in page.get("items", []) if i.get("contentDetails")]
        token = page.get("nextPageToken")
        if not token:
            break
    return ids[:limit]


async def _round_two(out, yt, ids, vid, two, dates, long_start, end) -> None:
    """What round one could not settle: batch size, Shorts, retention, referrers over a window, history."""
    long = {"startDate": long_start.isoformat(), "endDate": end.isoformat()}
    small = "views,estimatedMinutesWatched,likes"

    def q(window=dates, **params):
        return yt.analytics(ids="channel==MINE", **{**window, **params})

    for n in (25, 50, 100, 200):
        batch = ",".join(ids[:n])
        await _case(out, f"L{n}. {min(n, len(ids))} videos in one request", "the largest batch Google accepts",
                    q(dimensions="video,day", metrics=small, filters=f"video=={batch}", sort="day"))
    top = await _case(out, "M. most-viewed of 50 videos over 90 days", "video dimension with a video-list filter, no day",
                      q(long, dimensions="video", metrics="views", filters="video==" + ",".join(ids[:50]), sort="-views", maxResults=10))
    best = ((top or {}).get("rows") or [[vid]])[0][0]
    out.append(f"   (most-viewed video used below: {best})")

    for casing in ("shorts", "SHORTS"):
        await _case(out, f"N. videos filtered to creatorContentType=={casing}", "list the Shorts directly",
                    q(long, dimensions="video", metrics="views", filters=f"creatorContentType=={casing}", sort="-views", maxResults=200))
    await _case(out, "O. content type of one video", "ask about one video at a time",
                q(long, dimensions="creatorContentType", metrics="views", filters=f"video=={best}"))
    await _case(out, "P. content type per video, filtered to two", "does the filter make video,creatorContentType legal?",
                q(long, dimensions="video,creatorContentType", metrics="views", filters=f"video=={two}", sort="-views"))
    await _case(out, "Q. audience retention of the most-viewed video", "where viewers drop off",
                q(long, dimensions="elapsedVideoTimeRatio", metrics="audienceWatchRatio,relativeRetentionPerformance",
                  filters=f"video=={best};audienceType==ORGANIC", sort="elapsedVideoTimeRatio"))
    await _case(out, "R. traffic source types by day", "does the day dimension combine with source type?",
                q(dimensions="day,insightTrafficSourceType", metrics="views", filters=f"video=={best}", sort="day"))
    await _case(out, "S. referring sites, whole channel, 90 days", "attribution without a video filter",
                q(long, dimensions="insightTrafficSourceDetail", metrics="views,estimatedMinutesWatched",
                  filters="insightTrafficSourceType==EXT_URL", sort="-views", maxResults=25))
    await _case(out, "T. referring sites, one video, 90 days", "attribution per video over a window",
                q(long, dimensions="insightTrafficSourceDetail", metrics="views,estimatedMinutesWatched",
                  filters=f"video=={best};insightTrafficSourceType==EXT_URL", sort="-views", maxResults=25))
    await _case(out, "U. search terms, whole channel, 90 days", "what people searched for",
                q(long, dimensions="insightTrafficSourceDetail", metrics="views",
                  filters="insightTrafficSourceType==YT_SEARCH", sort="-views", maxResults=25))
    await _case(out, "V. impressions and click rate", "are thumbnail impressions in this API?",
                q(dimensions="day", metrics="videoThumbnailImpressions,videoThumbnailImpressionsClickRate", sort="day"))
    await _case(out, "W. how far back the history goes", "monthly views from 2015",
                yt.analytics(ids="channel==MINE", startDate="2015-01-01", endDate=end.isoformat(),
                             dimensions="month", metrics="views", sort="month"))


async def _round_four(out, yt, ids, two, long_start, end) -> None:
    """Who watches and how, before any of it is pulled (2026-11-05): engaged views (YouTube now counts
    every start or replay of a Short as a view), subscribed or not, country, device, age and gender,
    and traffic-source types by day. Each asked for the channel, by day, and for a few videos, so the
    printout says which shapes Google allows."""
    long = {"startDate": long_start.isoformat(), "endDate": end.isoformat()}
    batch = "video==" + ",".join(ids[:25])

    def q(window=long, **params):
        return yt.analytics(ids="channel==MINE", **{**window, **params})

    await _case(out, "X1. engaged views, channel by day", "is engagedViews in this API, beside views?",
                q(dimensions="day", metrics="views,engagedViews", sort="day"))
    await _case(out, "X2. engaged views per video by day", "can it join the daily video pull?",
                q(dimensions="video,day", metrics="views,engagedViews", filters=batch, sort="day"))
    await _case(out, "X3. engaged views by content type", "Shorts against videos",
                q(dimensions="creatorContentType", metrics="views,engagedViews"))
    await _case(out, "Y1. subscribed or not, channel", "how much comes from subscribers",
                q(dimensions="subscribedStatus", metrics="views,estimatedMinutesWatched,averageViewPercentage"))
    await _case(out, "Y2. subscribed or not, by day", "can it be a daily series?",
                q(dimensions="day,subscribedStatus", metrics="views,estimatedMinutesWatched", sort="day"))
    await _case(out, "Y3. subscribed or not, per video", "per video, for a few videos",
                q(dimensions="video,subscribedStatus", metrics="views", filters=batch, sort="-views", maxResults=50))
    await _case(out, "Z1. country, channel", "where viewers are",
                q(dimensions="country", metrics="views,estimatedMinutesWatched", sort="-views", maxResults=25))
    await _case(out, "Z2. country by day", "can it be a daily series?",
                q(dimensions="day,country", metrics="views", sort="day"))
    await _case(out, "Z3. country, two videos", "per video",
                q(dimensions="country", metrics="views", filters=f"video=={two}", sort="-views", maxResults=10))
    await _case(out, "D1. device type, channel", "phone, computer, TV, tablet",
                q(dimensions="deviceType", metrics="views,estimatedMinutesWatched", sort="-views"))
    await _case(out, "D2. device type by day", "can it be a daily series?",
                q(dimensions="day,deviceType", metrics="views", sort="day"))
    await _case(out, "D3. device type, two videos", "per video",
                q(dimensions="deviceType", metrics="views", filters=f"video=={two}", sort="-views"))
    await _case(out, "A1. age and gender, channel", "viewer percentages (signed-in viewers only)",
                q(dimensions="ageGroup,gender", metrics="viewerPercentage", sort="ageGroup"))
    await _case(out, "A2. age and gender, two videos", "per video",
                q(dimensions="ageGroup,gender", metrics="viewerPercentage", filters=f"video=={two}", sort="ageGroup"))
    await _case(out, "T1. traffic-source types by day, channel", "where views come from, over time",
                q(dimensions="day,insightTrafficSourceType", metrics="views", sort="day"))
    await _case(out, "T2. traffic-source types by day, a few videos", "the same with a video filter",
                q(dimensions="day,insightTrafficSourceType", metrics="views", filters=batch, sort="day"))


async def run_reach_probe(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Round 5: what the reach report really holds, so its import can be checked against it."""
    from . import reporting

    out = ["# Reporting API: the reach report"]
    async with YouTubeClient(settings, transport=transport) as yt:
        try:
            types = await reporting._pages(yt, "reportTypes", "reportTypes")
            reach = sorted(t.get("id", "") for t in types if "reach" in t.get("id", ""))
            out.append(f"report types offered: {len(types)}; reach ones: {', '.join(reach) or 'none'}")
            jobs = await reporting._pages(yt, "jobs", "jobs")
            out.append("jobs: " + ("; ".join(f"{j.get('reportTypeId')} (made {j.get('createTime')})" for j in jobs) or "none"))
            job = next((j for j in jobs if j.get("reportTypeId") == reporting.REACH_REPORT), None)
            if job is None:
                out.append("No reach job yet: the daily pull makes one on its next run.")
                return "\n".join(out)
            files = await reporting.list_reports(yt, job["id"])
            out.append(f"files: {len(files)}" + (f", {files[0].get('startTime')} to {files[-1].get('startTime')}" if files else ""))
            if files:
                body = await yt.download(files[-1]["downloadUrl"])
                lines = body.splitlines()
                out.append(f"newest file: {len(lines) - 1} rows; columns: {lines[0] if lines else '(empty)'}")
                out += ["   " + _clip(line, 160) for line in lines[1:1 + MAX_ROWS_SHOWN]]
        except YouTubeApiError as exc:
            out.append(f"REFUSED: HTTP {exc.status} {exc.reason}: {exc.message}")
    return "\n".join(out)


async def run_comments_probe(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Round 6: can the read-only sign-in list the channel's comments, and in what shape?"""
    out = ["# Comments (commentThreads)"]
    async with YouTubeClient(settings, transport=transport) as yt:
        try:
            channel = ((await yt.data("channels", part="id", mine="true")).get("items") or [{}])[0].get("id")
            body = await yt.data("commentThreads", part="snippet,replies", allThreadsRelatedToChannelId=channel,
                                 order="time", maxResults=5, textFormat="plainText")
        except YouTubeApiError as exc:
            out.append(f"REFUSED: HTTP {exc.status} {exc.reason}: {exc.message}")
            return "\n".join(out)
        items = body.get("items") or []
        out.append(f"OK: {len(items)} threads on the first page; next page: {'yes' if body.get('nextPageToken') else 'no'}")
        for thread in items[:MAX_ROWS_SHOWN]:
            snippet = thread.get("snippet") or {}
            top = (snippet.get("topLevelComment") or {}).get("snippet") or {}
            out.append(f"   video {snippet.get('videoId')}: {top.get('publishedAt')} by {_clip(top.get('authorDisplayName'), 20)} "
                       f"({top.get('likeCount')} likes, {snippet.get('totalReplyCount')} replies, "
                       f"{len((thread.get('replies') or {}).get('comments') or [])} carried): {_clip(top.get('textOriginal'), 50)}")
            out.append(f"     keys: {', '.join(sorted(top))}")
    return "\n".join(out)


def main() -> int:
    settings = get_settings()
    if settings.youtube_missing:
        print("These settings are blank: " + ", ".join(settings.youtube_missing), file=sys.stderr)
        return 1
    args = sys.argv[1:]
    try:
        if args[:1] == ["6"]:
            print(asyncio.run(run_comments_probe(settings)))
            return 0
        if args[:1] == ["5"]:
            print(asyncio.run(run_reach_probe(settings)))
            return 0
        if args[:1] == ["3"]:
            print(asyncio.run(run_diagnosis(settings, args[1] if len(args) > 1 else "")))
            return 0
        print(asyncio.run(run_probe(settings, round_no={"2": 2, "4": 4}.get(args[0] if args else "", 1))))
    except YouTubeError as exc:
        print(f"Probe stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
