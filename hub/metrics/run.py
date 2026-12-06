"""The long-running process: migrate, then pull once a day.

``cypher-metrics-run`` is what the container runs. The dashboard is a process of
its own (``cypher_metrics.web``, a second container), so neither can take the other
down; it reaches this loop only through the database: keys saved on its admin page
(``vault``, read before every pull) and "Pull now" (``pull_request``, checked every
minute while the loop waits). Failures are logged
and retried (``PULL_RETRY_MINUTES``) rather than ending the process, and the
process touches a heartbeat file every minute for the container's health check.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from . import migrate, vault
from .config import Settings, get_settings
from .db import connect, make_engine
from .health import HEARTBEAT_FILE
from .curator_client import CuratorClient, CuratorError
from .curator_puller import CuratorPuller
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
    log.info("Pulled: posts %d, readings %d, follower days %d, comments %d, A/B tests %d", report.posts, report.readings,
             report.follower_days, report.comments, report.tests)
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
    log.info("YouTube: %d videos, %d daily rows, %d classified, %d detailed, %d reach days%s", report.videos,
             report.daily_rows, report.classified, report.detailed, report.reach_rows,
             f", {len(report.skipped)} skipped" if report.skipped else "")
    return report.ok


async def pull_curator(engine: AsyncEngine, settings: Settings) -> bool:
    try:
        async with CuratorClient(settings) as client:
            report = await CuratorPuller(engine, client).run()
    except CuratorError as exc:
        log.error("Curator pull failed: %s", exc)
        return False
    except Exception:
        log.exception("Curator pull crashed")
        return False
    log.info("Curator: %d posts with their story's context", report.posts)
    return report.ok


async def _beat() -> None:
    """Touch the heartbeat every 30 seconds for as long as the event loop runs.

    A task of its own, so a pull that takes many minutes does not make the container look dead;
    if the loop itself hangs, the beat stops and the health check says so.
    """
    while True:
        HEARTBEAT.touch()
        await asyncio.sleep(30)


async def _sleep_until(target: datetime, engine: AsyncEngine | None = None) -> None:
    """Sleep to a naive-UTC time, or until "Pull now" is pressed on the admin page."""
    while (left := (target - utcnow()).total_seconds()) > 0:
        await asyncio.sleep(min(60, left))
        if engine is not None and await _requested(engine):
            return


async def _requested(engine: AsyncEngine) -> bool:
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text("SELECT 1 FROM pull_request WHERE taken_at IS NULL LIMIT 1"))).first() is not None
    except Exception:  # the database being away must not end the loop; the next pull will say so
        return False


async def take_requests(engine: AsyncEngine) -> set[str]:
    """Sources someone pressed "Pull now" for, marked taken so each press pulls once."""
    async with engine.begin() as conn:
        rows = (await conn.execute(text("SELECT id, source FROM pull_request WHERE taken_at IS NULL FOR UPDATE"))).all()
        if rows:
            await conn.execute(text("UPDATE pull_request SET taken_at = :now WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)), {"now": utcnow(), "ids": [r.id for r in rows]})
    return {r.source for r in rows}


async def mark_interrupted(engine: AsyncEngine) -> int:
    """Steps a killed process left "running" are marked interrupted, once, as this one starts.

    Only this process pulls on schedule, and a pull run by hand with `docker compose exec` dies
    with the container, so at start nothing can really still be running. The cursors were saved
    as the work went, so the next pull carries on from where the interrupted one stopped.
    """
    try:
        async with engine.begin() as conn:
            n = (await conn.execute(text(
                "UPDATE reading_run SET status = 'interrupted', finished_at = :now WHERE status = 'running'"),
                {"now": utcnow()})).rowcount
    except Exception as exc:  # cosmetic; never a reason to stop
        log.error("Could not mark interrupted pulls: %s", exc)
        return 0
    if n:
        log.info("Marked %d step(s) left running by the last process as interrupted.", n)
    return n


async def current_settings(engine: AsyncEngine, settings: Settings) -> Settings:
    """metrics.env's settings with any key saved on the admin page in its place."""
    try:
        return (await vault.effective_settings(engine, settings))[0]
    except Exception as exc:  # never let the vault end the loop; metrics.env's keys still work
        log.error("Could not read the keys saved on the admin page: %s", exc)
        return settings


async def serve(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    conn = connect(settings=settings)
    try:
        applied = migrate.migrate(conn)
    finally:
        conn.close()
    log.info("Migrations: %s", ", ".join(applied) if applied else "up to date")
    engine = make_engine(settings)
    beat = asyncio.create_task(_beat())
    try:
        await mark_interrupted(engine)
        first = await current_settings(engine, settings)
        if not first.posting_api_token:
            log.warning("POSTING_API_TOKEN is not set: pulling from the posting app is off until it is.")
        if not first.youtube_configured:
            log.info("YouTube is off (blank: %s).", ", ".join(first.youtube_missing))
        while True:
            now = utcnow()
            failed = False
            current = await current_settings(engine, settings)
            try:
                wanted = await take_requests(engine)
            except Exception as exc:
                log.error("Could not read the admin page's pull requests: %s", exc)
                wanted = set()
            if wanted:
                log.info("Pull now was pressed for: %s", ", ".join(sorted(wanted)))
            # Each source has its own "done today" marker, so one that fails is retried
            # without repeating the one that worked.
            for source, configured, run in (
                ("posting", bool(current.posting_api_token), pull),
                ("youtube", current.youtube_configured, pull_youtube),
                ("curator", bool(current.curator_api_token), pull_curator),
            ):
                if configured and (source in wanted or is_due(await last_ok_pull(engine, source), now, settings.pull_at, settings.tz)):
                    failed |= not await run(engine, current)
            if failed:
                log.info("Trying again in %d minutes.", settings.pull_retry_minutes)
                await _sleep_until(utcnow() + timedelta(minutes=settings.pull_retry_minutes), engine)
                continue
            target = next_run(utcnow(), settings.pull_at, settings.tz)
            log.info("Next pull at %s UTC", target.isoformat(timespec="minutes"))
            await _sleep_until(target, engine)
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
