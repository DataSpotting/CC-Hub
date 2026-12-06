"""The accounts' whole history: every post ever made, not just the last month.

The daily pass only lists each account's last ``engagement_service.MATCH_DAYS`` and
reads posts up to ``BACKFILL_DAYS`` old, so a post from before this app existed
was never seen. The metrics app's "all time" analysis needs them all, so the
operator starts a **history load** from the Results page:

1. **List.** Each platform's listing is paged back to the account's first post
   (``HISTORY_MAX_PAGES``; Reddit lists 1,000 at most), and every post not
   already stored is added as ``origin = "manual"``, exactly as the daily match
   adds one. Re-running it adds nothing twice.
2. **Read.** A post with no reading that is older than ``BACKFILL_DAYS`` gets
   one, labelled with the checkpoint that has come (30 for anything a month
   old, ``due_checkpoint``), so it reads like any other post's 30-day number.
   At most ``READS_PER_RUN`` a run, a short pause between calls, and a
   platform that keeps failing (a rate limit, most often) is left for the next
   day; the daily pass carries on with what remains of its budget.

**Followers have no history.** The platforms report only today's count, so
follower graphs start on the first day this app recorded one. Nothing here
changes the metrics export (``services/export.py``): the new rows and readings
reach the metrics part through its ordinary pull.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting import database
from hub.posting.models import EngagementSnapshot, PublishedPost
from hub.posting.services import engagement_service as es
from hub.posting.services import settings_service
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PlatformError
from hub.posting.timeutils import utcnow

logger = logging.getLogger(__name__)

STATUS_KEY = "history_status"
#: Pages of a platform's listing to walk back through (100 posts a page on most).
HISTORY_MAX_PAGES = 400
#: The start of "everything".
EPOCH = datetime(2000, 1, 1)
READS_PER_RUN = 300
#: Seconds between two readings of old posts, to stay well inside rate limits.
PAUSE = 0.5
#: Failures in a row on one platform before it is left until the next run.
GIVE_UP_AFTER = 3


def _old_unread(now: datetime):
    """Live, readable posts older than the daily pass reads, with no reading at all."""
    return (
        PublishedPost.status == "live",
        PublishedPost.external_id.is_not(None),
        PublishedPost.external_id.not_like(f"{es.DRY_RUN_PREFIX}%"),
        PublishedPost.posted_at < now - timedelta(days=es.BACKFILL_DAYS),
        ~exists().where(EngagementSnapshot.published_post_id == PublishedPost.id),
    )


async def read_old(
    session: AsyncSession, adapters, report: es.RunReport, *, now: datetime | None = None, limit: int = READS_PER_RUN
) -> int:
    """Read up to ``limit`` old posts that have never been read, newest first. Returns how many were tried."""
    now = now or utcnow()
    if limit <= 0:
        return 0
    work = [
        (row_id, platform, posted_at)
        for row_id, platform, posted_at in (
            await session.execute(
                select(PublishedPost.id, PublishedPost.platform, PublishedPost.posted_at)
                .where(*_old_unread(now))
                .order_by(PublishedPost.posted_at.desc())
                .limit(limit)
            )
        ).all()
    ]
    failing: dict[str, int] = {}
    tried = 0
    for row_id, platform, posted_at in work:
        if failing.get(platform, 0) >= GIVE_UP_AFTER:
            continue
        checkpoint = es.due_checkpoint(posted_at, set(), now)
        if checkpoint is None:
            continue
        try:
            row = await session.get(PublishedPost, row_id)
            if row is None:
                continue
            before = report.failed_by.get(platform, 0)
            snapshot = await es.take_reading(session, row, checkpoint, adapters, report, now=now)
            tried += 1
            if snapshot is None and report.failed_by.get(platform, 0) > before:
                failing[platform] = failing.get(platform, 0) + 1
            elif snapshot is not None:
                failing[platform] = 0
        except Exception:
            logger.exception("Reading old post %s failed", row_id)
            await session.rollback()
        if PAUSE:
            await asyncio.sleep(PAUSE)
    return tried


async def pending(session: AsyncSession, now: datetime | None = None) -> dict[str, int]:
    """Old posts still waiting for their one reading, per platform."""
    now = now or utcnow()
    rows = await session.execute(
        select(PublishedPost.platform, func.count(PublishedPost.id)).where(*_old_unread(now)).group_by(PublishedPost.platform)
    )
    return {platform: int(n) for platform, n in rows.all()}


async def load(now: datetime | None = None) -> dict[str, dict]:
    """List every account back to its first post, add what is missing, then read a first batch."""
    now = now or utcnow()
    report = es.RunReport()
    async with database.SessionLocal() as session:
        status = dict(await settings_service._read(session, STATUS_KEY) or {})
        adapters = es._Adapters(session)
        for platform, cls in registry.ADAPTERS.items():
            if not getattr(cls, "supports_metrics", False):
                continue
            adapter = await adapters.get(platform)
            if adapter is None:
                continue
            entry = {"started_at": now.isoformat()}
            try:
                remote = await adapter.list_recent(EPOCH, max_pages=HISTORY_MAX_PAGES)
                ids = [r.external_id for r in remote if r.external_id]
                known = set(
                    (
                        await session.execute(
                            select(PublishedPost.external_id).where(
                                PublishedPost.platform == platform, PublishedPost.external_id.in_(ids or [""])
                            )
                        )
                    ).scalars()
                )
                before = report.imported
                await es.import_remote(session, platform, remote, known, report, now=now)
                dates = [r.posted_at for r in remote if r.posted_at]
                entry.update(listed=len(remote), added=report.imported - before,
                             oldest=min(dates).isoformat() if dates else None)
            except PlatformError as exc:
                entry["error"] = exc.message[:300]
            except Exception as exc:  # one account must not cost the others theirs
                logger.exception("Loading the %s history failed", platform)
                await session.rollback()
                entry["error"] = f"Unexpected error: {exc}"[:300]
            entry["finished_at"] = utcnow().isoformat()
            status[platform] = entry
            await settings_service._write(session, STATUS_KEY, dict(status))  # a new dict, so the change is seen
        await read_old(session, adapters, report, now=now)
    logger.info("History load: %s", report.summary())
    return status


async def load_in_background() -> None:
    """The scheduler job behind the Results page's "Load full history"."""
    try:
        await load()
    except Exception:
        logger.exception("The history load failed")


async def history_status(session: AsyncSession) -> dict[str, dict]:
    return dict(await settings_service._read(session, STATUS_KEY) or {})
