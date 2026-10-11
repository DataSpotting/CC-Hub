"""The collect -> trends -> score -> draft -> sync cycle, and its schedule.

Inside ``serve`` the cycle runs on an interval; from Task Scheduler or a
terminal it is ``python -m curator all``. Both call ``run_cycle``. A cycle
missed while the PC slept is not made up: the next one collects whatever is
new since, so nothing is lost by skipping.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from curator import database
from curator.collection import (
    CROSS_STATUS_KEY,
    CollectionReport,
    collect_articles,
    collect_trends,
    set_state,
)
from curator.config import CuratorSettings
from curator.crosstrends import CrossReport, build_clusters
from curator.drafting import DraftReport, draft_client, draft_pending, platform_rules
from curator.droplet import DropletClient, DropletError
from curator.housekeeping import PruneResult, prune
from curator.posting import SyncReport, sync
from curator.scoring import OllamaClient, ScoringReport, score_pending
from curator.timeutils import utcnow

ALL_STAGES: tuple[str, ...] = ("collect", "trends", "score", "draft", "sync")

logger = logging.getLogger(__name__)

#: Ollama calls are slow; collection calls are not. One client for both,
#: with per-request timeouts set where each call is made.
HTTP_LIMITS = httpx.Limits(max_connections=10)


@dataclass
class CycleReport:
    collection: CollectionReport | None = None
    trends: tuple[int, str | None] | None = None
    cross: CrossReport | None = None
    scoring: ScoringReport | None = None
    drafting: DraftReport | None = None
    sync: SyncReport | None = None
    notes: list[str] | None = None


async def run_cycle(
    settings: CuratorSettings,
    *,
    stages: tuple[str, ...] = ALL_STAGES,
    dry_run: bool = False,
    score_limit: int | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    droplet: DropletClient | None = None,
) -> CycleReport:
    """Run the requested stages in order. One failing does not stop the next."""
    report = CycleReport()
    maker = database.sessionmaker()
    async with httpx.AsyncClient(limits=HTTP_LIMITS, transport=transport) as client:
        if "collect" in stages:
            async with maker() as session:
                report.collection = await collect_articles(
                    session, client, settings, dry_run=dry_run
                )
        if "trends" in stages:
            async with maker() as session:
                report.trends = await collect_trends(session, client, settings, dry_run=dry_run)
            if not dry_run:
                # Which topics are on several boards at once. Never fatal: a
                # failure here only means the Across platforms tab is stale.
                async with maker() as session:
                    try:
                        report.cross = await build_clusters(session, client, settings)
                        await set_state(session, CROSS_STATUS_KEY, {
                            "method": report.cross.method, "count": report.cross.clusters,
                            "note": report.cross.note, "at": utcnow().isoformat()})
                        await session.commit()
                    except Exception as exc:
                        logger.exception("Cross-platform matching failed")
                        report.cross = CrossReport(note=f"Cross-platform matching failed: {exc}")
        if "score" in stages:
            async with maker() as session:
                report.scoring = await score_pending(
                    session,
                    OllamaClient(client, settings),
                    limit=score_limit or settings.score_batch_size,
                    dry_run=dry_run,
                    # --limit asks for one batch of that size; otherwise take
                    # batches until nothing is left.
                    drain=score_limit is None,
                    max_minutes=settings.score_max_minutes,
                )

        droplet = droplet or DropletClient(settings, transport=transport)
        if "draft" in stages and not dry_run:
            fetched = None
            if settings.posting_configured:
                try:
                    fetched = await droplet.platforms()
                except DropletError as exc:
                    # Drafting does not need the droplet; the cached or
                    # built-in limits will do until it is back.
                    report.notes = [*(report.notes or []), f"Platform limits: {exc}"]
            async with maker() as session:
                rules = await platform_rules(session, settings, fetched)
                report.drafting = await draft_pending(
                    session, draft_client(client, settings), settings, rules
                )
        if "sync" in stages and not dry_run and settings.posting_configured:
            report.sync = await sync(maker, droplet)
    return report


async def run_prune(settings: CuratorSettings, *, dry_run: bool = False) -> PruneResult:
    async with database.sessionmaker()() as session:
        return await prune(session, settings.prune_after_days, dry_run=dry_run)


class CuratorScheduler:
    """Runs the cycle on an interval inside the web server.

    ``max_instances=1`` plus the lock keep a slow scoring run from overlapping
    the next one, or a "Run now" click from the page.
    """

    def __init__(self, settings: CuratorSettings) -> None:
        self.settings = settings
        self.scheduler = AsyncIOScheduler(timezone=UTC)
        self.lock = asyncio.Lock()
        self.last_run: datetime | None = None
        self.last_report: CycleReport | None = None

    def start(self) -> None:
        self.scheduler.add_job(
            self.cycle,
            "interval",
            minutes=self.settings.collect_interval_minutes,
            # A minute after start-up, so the page is usable first.
            next_run_time=datetime.now(UTC) + timedelta(minutes=1),
            id="cycle",
            max_instances=1,
            coalesce=True,
        )
        self.scheduler.add_job(
            self.prune, "interval", hours=24, id="prune", max_instances=1, coalesce=True
        )
        self.scheduler.start()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    @property
    def busy(self) -> bool:
        return self.lock.locked()

    def next_run(self) -> datetime | None:
        job = self.scheduler.get_job("cycle") if self.scheduler.running else None
        return job.next_run_time if job else None

    async def cycle(self, stages: tuple[str, ...] = ALL_STAGES) -> None:
        if self.lock.locked():
            logger.info("A run is already in progress; skipping this one.")
            return
        async with self.lock:
            try:
                self.last_report = await run_cycle(self.settings, stages=stages)
            except Exception:
                logger.exception("Curator cycle failed")
            finally:
                self.last_run = datetime.now(UTC).replace(tzinfo=None)

    async def prune(self) -> None:
        try:
            result = await run_prune(self.settings)
            logger.info("Pruned %d articles and %d trends", result.articles, result.trends)
        except Exception:
            logger.exception("Prune failed")
