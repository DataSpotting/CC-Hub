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
    get_state,
    set_state,
)
from curator.config import CuratorSettings
from curator.crosstrends import CrossReport, build_clusters
from curator.drafting import DraftReport, draft_client, draft_pending, platform_rules
from curator.droplet import DropletClient, DropletError
from curator.foryou import ForYouReport
from curator.foryou import refresh as refresh_for_you
from curator.housekeeping import PruneResult, prune
from curator.posting import SyncReport, sync
from curator.scoring import OllamaClient, ScoringReport, score_pending
from curator.timeutils import utcnow

#: "foryou" follows "score": it ranks what scoring and folding just settled.
#: "prune" is last and runs only when the last prune is a day old, so a PC that
#: collects from the command line or Task Scheduler, never ``serve``, prunes too.
ALL_STAGES: tuple[str, ...] = ("collect", "trends", "score", "foryou", "draft", "sync", "prune")
#: When the last prune ran, in ``app_state``: shared by every way the app runs.
LAST_PRUNE_KEY = "last_prune"
PRUNE_EVERY = timedelta(hours=24)

logger = logging.getLogger(__name__)

#: Ollama calls are slow; collection calls are not. One client for both,
#: with per-request timeouts set where each call is made.
HTTP_LIMITS = httpx.Limits(max_connections=10)
#: After start-up, before the first prune: clear of the first cycle's start.
PRUNE_DELAY_MINUTES = 10


@dataclass
class CycleReport:
    collection: CollectionReport | None = None
    trends: tuple[int, str | None] | None = None
    cross: CrossReport | None = None
    scoring: ScoringReport | None = None
    for_you: ForYouReport | None = None
    drafting: DraftReport | None = None
    sync: SyncReport | None = None
    pruned: PruneResult | None = None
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
    """Run the requested stages in order. One failing does not stop the next:
    each stage's own failures are handled inside it, and anything it did not
    expect is logged and noted here, so a broken feed cannot cost the cycle its
    scoring or its sync."""
    report = CycleReport()
    maker = database.sessionmaker()

    def note(line: str) -> None:
        report.notes = [*(report.notes or []), line]

    async def stage(name: str, work):
        try:
            return await work()
        except Exception as exc:
            logger.exception("The %s stage failed", name)
            note(f"The {name} stage failed: {exc.__class__.__name__}: {exc}")
            return None

    async with httpx.AsyncClient(limits=HTTP_LIMITS, transport=transport) as client:
        droplet = droplet or DropletClient(settings, transport=transport)

        async def collect():
            async with maker() as session:
                return await collect_articles(session, client, settings, dry_run=dry_run)

        async def trends():
            async with maker() as session:
                return await collect_trends(session, client, settings, dry_run=dry_run)

        async def cross():
            # Which topics are on several boards at once. A failure here only
            # means the Across platforms tab is stale.
            async with maker() as session:
                found = await build_clusters(session, client, settings)
                await set_state(session, CROSS_STATUS_KEY, {
                    "method": found.method, "count": found.clusters,
                    "note": found.note, "at": utcnow().isoformat()})
                await session.commit()
                return found

        async def score():
            async with maker() as session:
                return await score_pending(
                    session,
                    OllamaClient(client, settings),
                    limit=score_limit or settings.score_batch_size,
                    dry_run=dry_run,
                    # --limit asks for one batch of that size; otherwise take
                    # batches until nothing is left.
                    drain=score_limit is None,
                    max_minutes=settings.score_max_minutes,
                )

        async def rank_for_you():
            async with maker() as session:
                return await refresh_for_you(session, client, settings)

        async def draft():
            fetched = None
            if settings.posting_configured:
                try:
                    fetched = await droplet.platforms()
                except DropletError as exc:
                    # Drafting does not need the droplet; the cached or
                    # built-in limits will do until it is back.
                    note(f"Platform limits: {exc}")
            async with maker() as session:
                rules = await platform_rules(session, settings, fetched)
                return await draft_pending(session, draft_client(client, settings), settings, rules)

        if "collect" in stages:
            report.collection = await stage("collect", collect)
        if "trends" in stages:
            report.trends = await stage("trends", trends)
            if not dry_run:
                report.cross = await stage("cross-platform", cross)
                if report.cross is None:
                    report.cross = CrossReport(note="Cross-platform matching failed; see the log.")
        if "score" in stages:
            report.scoring = await stage("score", score)
        if "foryou" in stages and not dry_run:
            report.for_you = await stage("for you", rank_for_you)
        if "draft" in stages and not dry_run:
            report.drafting = await stage("draft", draft)
        if "sync" in stages and not dry_run and settings.posting_configured:
            report.sync = await stage("sync", lambda: sync(maker, droplet))
        if "prune" in stages and not dry_run:
            report.pruned = await stage("prune", lambda: prune_if_due(settings))
    return report


async def run_prune(
    settings: CuratorSettings, *, dry_run: bool = False, now: datetime | None = None
) -> PruneResult:
    now = now or utcnow()
    async with database.sessionmaker()() as session:
        result = await prune(session, settings.prune_after_days, now=now, dry_run=dry_run)
        if not dry_run:
            await set_state(session, LAST_PRUNE_KEY, {"at": now.isoformat(), "articles": result.articles})
            await session.commit()
        return result


async def prune_if_due(settings: CuratorSettings, *, now: datetime | None = None) -> PruneResult | None:
    """Prune unless the last prune, by any route, was within the day."""
    now = now or utcnow()
    async with database.sessionmaker()() as session:
        last = (await get_state(session, LAST_PRUNE_KEY)).get("at")
    if last and now - datetime.fromisoformat(last) < PRUNE_EVERY:
        return None
    return await run_prune(settings, now=now)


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
            self.prune,
            "interval",
            hours=24,
            # Soon after start-up as well as daily: an interval job otherwise
            # first fires a day after the server starts, and a PC restarted
            # each day would never prune at all.
            next_run_time=datetime.now(UTC) + timedelta(minutes=PRUNE_DELAY_MINUTES),
            id="prune",
            max_instances=1,
            coalesce=True,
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
                await run_cycle(self.settings, stages=stages)
            except Exception:
                logger.exception("Curator cycle failed")
            finally:
                self.last_run = datetime.now(UTC).replace(tzinfo=None)

    async def prune(self) -> None:
        try:
            result = await run_prune(self.settings)
            logger.info("Pruned %d articles, %d trends and %d photos",
                        result.articles, result.trends, result.photos)
        except Exception:
            logger.exception("Prune failed")
