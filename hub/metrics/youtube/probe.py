"""Ask Google, with the real account, which report shapes work -- and say what came back.

Written because the Analytics API's rules (which dimensions combine, whether
every video's daily numbers come in one request, how a Short is told apart)
could not be checked from where this was built. Run it once against the real
channel and send the printout back; the pull is then built on those answers.

``python -m cypher_metrics.youtube.probe`` (or cypher-metrics-youtube-probe). It
only reads. The printout holds video ids, short titles and counts -- no token,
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


async def run_probe(settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, today: datetime | None = None) -> str:
    today = today or datetime.now(UTC)
    end = (today - timedelta(days=3)).date()  # the newest days are not final yet
    start, long_start = end - timedelta(days=6), end - timedelta(days=89)
    dates = {"startDate": start.isoformat(), "endDate": end.isoformat()}
    out = [f"YouTube probe, {today:%Y-%m-%d %H:%M} UTC, report window {start} to {end}"]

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


def main() -> int:
    settings = get_settings()
    if settings.youtube_missing:
        print("These settings are blank: " + ", ".join(settings.youtube_missing), file=sys.stderr)
        return 1
    try:
        print(asyncio.run(run_probe(settings)))
    except YouTubeError as exc:
        print(f"Probe stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
