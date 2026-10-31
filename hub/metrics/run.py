"""The long-running process: migrate, then pull once a day.

``cypher-metrics-run`` is what the container runs. The web app will later live
in this same process; until then it is only the schedule. Failures are logged
and retried (``PULL_RETRY_MINUTES``) rather than ending the process, and the
process touches a heartbeat file every minute for the container's health check.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from . import migrate
from .config import Settings, get_settings
from .db import connect, make_engine
from .health import HEARTBEAT_FILE
from .posting_client import PostingClient, PostingError
from .puller import COMPLETE, Puller
from .youtube.client import YouTubeClient, YouTubeError
from .youtube.puller import YouTubePuller
from .schedule import is_due, next_run

log = logging.getLogger(__name__)
HEARTBEAT = Path(HEARTBEAT_FILE)


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def last_ok_pull(engine: AsyncEngine, source: str = "posting") -> datetime | None:
    """When the last pull of one source that finished every step completed."""
    async with engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT c.updated_at FROM pull_cursor c JOIN source s ON s.id = c.source_id "
            "WHERE s.name = :source AND c.stream = :s"
        ), {"source": source, "s": COMPLETE})).first()
    return row[0] if row else None


async def pull(engine: AsyncEngine, settings: Settings) -> bool:
    try:
        async with PostingClient(settings) as client:
            await client.ping()
            report = await Puller(engine, client, settings).run()
    except PostingError as exc:
        log.error("Pull failed: %s", exc)
        return False
    except Exception:
        # Whatever it was, the loop carries on: a crash here restarts the container, which would
        # repeat the same pull every minute.
        log.exception("Pull crashed")
        return False
    log.info("Pulled: posts %d, readings %d, follower days %d", report.posts, report.readings, report.follower_days)
    for stream, why in report.stopped.items():
        log.error("%s stopped: %s", stream, why)
    return report.ok


async def pull_youtube(engine: AsyncEngine, settings: Settings) -> bool:
    try:
        async with YouTubeClient(settings) as client:
            report = await YouTubePuller(engine, client, settings).run()
    except YouTubeError as exc:
        log.error("YouTube pull failed: %s", exc)
        return False
    except Exception:
        log.exception("YouTube pull crashed")
        return False
    log.info("YouTube: %d videos, %d daily rows, %d classified, %d detailed%s", report.videos, report.daily_rows,
             report.classified, report.detailed, f", {len(report.skipped)} skipped" if report.skipped else "")
    return report.ok


async def _beat() -> None:
    """Touch the heartbeat every 30 seconds for as long as the event loop runs.

    A task of its own, so a pull that takes many minutes does not make the container look dead;
    if the loop itself hangs, the beat stops and the health check says so.
    """
    while True:
        HEARTBEAT.touch()
        await asyncio.sleep(30)


async def _sleep_until(target: datetime) -> None:
    """Sleep to a naive-UTC time."""
    while (left := (target - utcnow()).total_seconds()) > 0:
        await asyncio.sleep(min(60, left))


async def serve(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    conn = connect(settings=settings)
    try:
        applied = migrate.migrate(conn)
    finally:
        conn.close()
    log.info("Migrations: %s", ", ".join(applied) if applied else "up to date")
    if not settings.posting_api_token:
        log.warning("POSTING_API_TOKEN is not set: pulling from the posting app is off until it is.")
    if not settings.youtube_configured:
        log.info("YouTube is off (blank: %s).", ", ".join(settings.youtube_missing))
    engine = make_engine(settings)
    beat = asyncio.create_task(_beat())
    try:
        while True:
            now = utcnow()
            failed = False
            # Each source has its own "done today" marker, so one that fails is retried
            # without repeating the one that worked.
            for source, configured, run in (
                ("posting", bool(settings.posting_api_token), pull),
                ("youtube", settings.youtube_configured, pull_youtube),
            ):
                if configured and is_due(await last_ok_pull(engine, source), now, settings.pull_at, settings.tz):
                    failed |= not await run(engine, settings)
            if failed:
                log.info("Trying again in %d minutes.", settings.pull_retry_minutes)
                await _sleep_until(utcnow() + timedelta(minutes=settings.pull_retry_minutes))
                continue
            target = next_run(utcnow(), settings.pull_at, settings.tz)
            log.info("Next pull at %s UTC", target.isoformat(timespec="minutes"))
            await _sleep_until(target)
    finally:
        beat.cancel()
        await engine.dispose()


def main() -> int:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every request at INFO; a pull is hundreds of pages, and the
    # "Pulled: ..." line already says what happened.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(serve(settings))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
