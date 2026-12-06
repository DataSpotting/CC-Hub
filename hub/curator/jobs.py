"""The collect -> trends -> score -> draft -> sync cycle, and its schedule.

Inside ``serve`` the cycle runs on an interval; from Task Scheduler or a
terminal it is ``python -m hub.curator all``. Both call ``run_cycle``. A cycle
missed while the PC slept is not made up: the next one collects whatever is
new since, so nothing is lost by skipping.

With a ``SCORE_WINDOW`` the whole cycle (``window=True``) leaves Ollama alone
outside it, and a second job checks every 30 minutes inside it for articles
waiting to be scored (``curator.window``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from hub.curator import database, fulltext
from hub.curator import window as score_window
from hub.curator.collection import (
    CROSS_STATUS_KEY,
    CollectionReport,
    collect_articles,
    collect_trends,
    get_state,
    set_state,
)
from hub.curator.config import CuratorSettings
from hub.curator.crosstrends import CrossReport, build_clusters
from hub.curator.drafting import DraftReport, draft_client, draft_pending, platform_rules
from hub.curator.droplet import DropletClient, DropletError
from hub.curator.email_feed import collect_email
from hub.curator.foryou import ForYouReport
from hub.curator.foryou import refresh as refresh_for_you
from hub.curator.housekeeping import PruneResult, prune
from hub.curator.posting import SyncReport, sync
from hub.curator.scoring import (
    OllamaClient,
    ScoringReport,
    ollama_answers,
    score_pending,
    scoring_status,
)
from hub.curator.timeutils import utcnow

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
    window: bool = False,
    email: bool = True,
    now: datetime | None = None,
) -> CycleReport:
    """Run the requested stages in order. One failing does not stop the next:
    each stage's own failures are handled inside it, and anything it did not
    expect is logged and noted here, so a broken feed cannot cost the cycle its
    scoring or its sync.

    ``window`` is for the schedule and "Run everything now": with a scoring
    window set, scoring and For you run only inside it (and stop at its end),
    trend clusters outside it are matched by words, and drafting runs only if
    Ollama answers. A stage asked for by name is a deliberate request and runs.
    """
    report = CycleReport()
    maker = database.sessionmaker()
    now = now or utcnow()
    windowed = window and settings.score_window_times is not None
    open_now = not windowed or score_window.in_window(settings, now)
    until = score_window.window_end(settings, now) if windowed else None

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
                report = await collect_articles(session, client, settings, dry_run=dry_run)
            # The PC's newsletter digests, in their own session and never fatal:
            # a PC that is off must not cost the feeds their run.
            if not email:
                return report
            try:
                async with maker() as session:
                    pulled = await collect_email(session, client, settings, dry_run=dry_run)
            except Exception as exc:
                logger.exception("Pulling email digests failed")
                note(f"Email digests failed: {exc.__class__.__name__}: {exc}")
                pulled = None
            if pulled is not None:
                report.sources.append(pulled)
            return report

        async def trends():
            async with maker() as session:
                return await collect_trends(session, client, settings, dry_run=dry_run)

        async def cross():
            # Which topics are on several boards at once. A failure here only
            # means the Across platforms tab is stale.
            async with maker() as session:
                found = await build_clusters(session, client, settings, use_ollama=open_now)
                await set_state(session, CROSS_STATUS_KEY, {
                    "method": found.method, "count": found.clusters,
                    "note": found.note, "at": utcnow().isoformat()})
                await session.commit()
                return found

        async def score():
            started = utcnow()
            async with maker() as session:
                result = await score_pending(
                    session,
                    OllamaClient(client, settings),
                    limit=score_limit or settings.score_batch_size,
                    dry_run=dry_run,
                    # --limit asks for one batch of that size; otherwise take
                    # batches until nothing is left.
                    drain=score_limit is None,
                    max_minutes=settings.score_max_minutes,
                    until=until,
                )
                if not dry_run:
                    await record_score_run(session, result, started, drained=score_limit is None)
                return result

        async def rank_for_you():
            async with maker() as session:
                return await refresh_for_you(session, client, settings)

        async def draft():
            if settings.drafts_per_cycle <= 0:
                return DraftReport(skipped="Drafting is off (DRAFTS_PER_CYCLE=0).")
            if windowed and not await ollama_answers(client, settings):
                return DraftReport(skipped="Ollama does not answer; drafting waits for it.")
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
        if not open_now and ({"score", "foryou"} & set(stages)):
            note(f"Scoring and For you wait for the scoring window ({score_window.describe(settings)}).")
        elif windowed and "score" in stages and not await ollama_answers(client, settings):
            # Asked first so the queue is not marked with three failures each
            # half-hour the PC is off inside the window.
            note(f"Ollama does not answer at {settings.ollama_url}; scoring waits for it.")
        else:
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
            # Fetched article text has its own, shorter clock: the fallback for a
            # server restarted between its six-hourly runs, or never started.
            await stage("text prune", lambda: prune_text_if_due())
    return report


async def record_score_run(session, result: ScoringReport, started: datetime, *,
                           drained: bool, now: datetime | None = None) -> None:
    """Remember the run for the Articles page and for Catch up. Only a run that
    took everything waiting, and was not stopped by Ollama failing, counts as
    done: one batch (``--limit``) or a PC switched off midway does not."""
    complete = drained and result.finished
    record = {"started": started.isoformat(), "finished": (now or utcnow()).isoformat(),
              "scored": result.scored, "stopped": result.stopped, "complete": complete}
    await set_state(session, score_window.LAST_RUN_KEY, record)
    if complete:
        await set_state(session, score_window.LAST_DONE_KEY, record)
    await session.commit()


async def score_queue_waiting(settings: CuratorSettings) -> int:
    """Articles worth a run: a reply the model could not read is left to the
    cycle, or every half-hour check would ask about it again."""
    async with database.sessionmaker()() as session:
        status = await scoring_status(session)
        return status.waiting - status.reply_failed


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


async def run_text_prune(*, now: datetime | None = None) -> int:
    """Clear fetched article text (``fulltext.prune_text``) and note when."""
    now = now or utcnow()
    async with database.sessionmaker()() as session:
        cleared = await fulltext.prune_text(session, now=now)
        await set_state(session, fulltext.LAST_PRUNE_KEY, {"at": now.isoformat(), "cleared": cleared})
        await session.commit()
    return cleared


async def prune_text_if_due(*, now: datetime | None = None) -> int | None:
    """Clear fetched text unless that was done, by any route, within
    ``fulltext.PRUNE_EVERY``."""
    now = now or utcnow()
    async with database.sessionmaker()() as session:
        last = (await get_state(session, fulltext.LAST_PRUNE_KEY)).get("at")
    if last and now - datetime.fromisoformat(last) < fulltext.PRUNE_EVERY:
        return None
    return await run_text_prune(now=now)


async def run_email_pull(
    settings: CuratorSettings, *, transport: httpx.AsyncBaseTransport | None = None
):
    """Pull the PC's newsletter digests and nothing else. Never raises: a PC that
    is off is the normal case, and the scheduled pull just tries again later."""
    try:
        async with httpx.AsyncClient(limits=HTTP_LIMITS, transport=transport) as client:
            async with database.sessionmaker()() as session:
                report = await collect_email(session, client, settings)
    except Exception:
        logger.exception("Pulling email digests failed")
        return None
    if report is not None:
        if report.error:
            logger.warning("Email digests: %s", report.error)
        else:
            logger.info("Email digests: %d new, %d skipped", report.result.stored, report.result.skipped)
    return report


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
            self.scheduled_cycle,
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
        # Fetched article text, on a fixed schedule: every six hours on the clock.
        self.scheduler.add_job(
            self.prune_text,
            "cron",
            hour="*/6",
            minute=5,
            timezone=self.settings.tz,
            id="text-prune",
            max_instances=1,
            coalesce=True,
        )
        times = self.settings.score_window_times
        if times is not None:
            # Every half hour from the window's start, so 07:15-12:00 checks at
            # 07:15, not 07:30. The job only acts inside the window.
            minute = times[0].minute
            self.scheduler.add_job(
                self.window_check,
                "cron",
                minute=",".join(str(m) for m in sorted({minute, (minute + 30) % 60})),
                timezone=self.settings.tz,
                id="score-window",
                max_instances=1,
                coalesce=True,
            )
        for index, at in enumerate(self.settings.email_pull_at or []):
            self.scheduler.add_job(
                self.pull_email,
                "cron",
                hour=at.hour,
                minute=at.minute,
                timezone=self.settings.tz,
                id=f"email-pull-{index}",
                max_instances=1,
                coalesce=True,
                # A long scoring run holds the lock; the pull still goes after it.
                misfire_grace_time=3600,
            )
        self.scheduler.start()

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    @property
    def busy(self) -> bool:
        return self.lock.locked()

    @property
    def running(self) -> bool:
        return self.scheduler.running

    def next_run(self) -> datetime | None:
        job = self.scheduler.get_job("cycle") if self.scheduler.running else None
        return job.next_run_time if job else None

    def next_scoring(self, now: datetime | None = None) -> datetime | None:
        """When scoring is next tried, naive UTC: the window's next check, or
        with no window the next cycle. None when nothing is scheduled."""
        if not self.scheduler.running:
            return None
        if self.settings.score_window_times is not None:
            return score_window.next_check(self.settings, now or utcnow())
        upcoming = self.next_run()
        return upcoming.astimezone(UTC).replace(tzinfo=None) if upcoming else None

    async def cycle(
        self, stages: tuple[str, ...] = ALL_STAGES, *, window: bool = False, email: bool = True
    ) -> None:
        if self.lock.locked():
            logger.info("A run is already in progress; skipping this one.")
            return
        async with self.lock:
            try:
                await run_cycle(self.settings, stages=stages, window=window, email=email)
            except Exception:
                logger.exception("Curator cycle failed")
            finally:
                self.last_run = datetime.now(UTC).replace(tzinfo=None)

    async def scheduled_cycle(self) -> None:
        # With pull times the digests are pulled at those times, not every cycle.
        await self.cycle(window=True, email=self.settings.email_pull_at is None)

    async def pull_email(self) -> None:
        """A scheduled pull of the PC's digests, after any run in progress."""
        async with self.lock:
            await run_email_pull(self.settings)

    async def window_check(self) -> None:
        """Inside the window: score, rank and draft if anything is waiting and
        Ollama answers. Quiet otherwise -- it runs every half hour."""
        if self.lock.locked() or not score_window.in_window(self.settings, utcnow()):
            return
        try:
            if not await score_queue_waiting(self.settings):
                return
            async with httpx.AsyncClient() as client:
                if not await ollama_answers(client, self.settings):
                    logger.info("Scoring window: Ollama does not answer; trying again in 30 minutes.")
                    return
        except Exception:
            logger.exception("Scoring window check failed")
            return
        await self.cycle(("score", "foryou", "draft"), window=True)

    async def prune(self) -> None:
        try:
            result = await run_prune(self.settings)
            logger.info("Pruned %d articles, %d trends and %d photos",
                        result.articles, result.trends, result.photos)
        except Exception:
            logger.exception("Prune failed")

    async def prune_text(self) -> None:
        try:
            cleared = await run_text_prune()
            logger.info("Cleared the fetched text of %d articles", cleared)
        except Exception:
            logger.exception("Clearing fetched article text failed")
