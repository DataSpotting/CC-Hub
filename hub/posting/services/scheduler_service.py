"""Event-driven scheduler.

The spec polled the database every 60 seconds. This does not poll at all.

Each pending post gets a one-shot job registered at its exact scheduled time,
so a 7:10 PM post fires at 7:10:00 rather than up to a minute late, and the
process sits idle in between -- no query, no wake. A single daily job pulls the
next day's posts into the scheduler and sweeps for anything missed, which is
roughly one wake a day instead of 1,440.

Recurring series are materialised one row at a time: when a series head fires
it publishes, then inserts the next occurrence as a fresh pending row. Every
job is therefore a one-shot on a concrete row, and a restart rebuilds all of
them by the same path.

The APScheduler jobstore is deliberately in memory. ``scheduled_posts`` is the
only source of truth; a persistent jobstore would be a second one, free to
drift out of sync with it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from hub.posting.config import settings
from hub.posting.database import SessionLocal
from hub.posting.models import ScheduledPost
from hub.posting.services import posting_service
from hub.posting.services.recurrence import next_occurrence
from hub.posting.timeutils import aware_utcnow, to_aware_utc, utcnow

logger = logging.getLogger(__name__)

JOB_PREFIX = "post:"
#: Deliberately not under JOB_PREFIX: these are not posts, and the stale-job
#: sweep in rehydrate() would cancel them.
MEDIA_JOB_PREFIX = "media-cleanup:"
#: Reading a published post's numbers (engagement_service); not posts either.
METRICS_JOB_PREFIX = "metrics:"
ENGAGEMENT_JOB_ID = "engagement-pass"
ENGAGEMENT_STARTUP_DELAY_MINUTES = 5
REFILL_JOB_ID = "horizon-refill"

#: Set in a series row's options once its successor exists. A series moves on
#: only from its head; a row that already handed on -- sent again with Retry,
#: and then retried or skipped -- must never make a second successor, which
#: would fork the series and post every slot twice.
SERIES_HANDED_ON = "series_handed_on"

#: How long shutdown waits for posts that are mid-send. Comfortably inside the
#: systemd unit's TimeoutStopSec=30, after which systemd sends SIGKILL.
SHUTDOWN_DRAIN_SECONDS = 20.0

#: First key of the scheduler's advisory lock; the second is a hash of
#: scheduler_lock_name(). Any fixed number does, as long as nothing else in the
#: database takes advisory locks under it ("SMP" in ASCII).
LOCK_CLASS_KEY = 0x534D50

#: The least the refill may look ahead, whatever SCHEDULER_HORIZON_HOURS says.
#: The refill is daily in local time, so on the night the clocks go back the
#: next one is 25 hours away -- and a 24-hour horizon left that last hour's
#: posts unregistered (the stale-job sweep even removed them), to fire up to
#: an hour late. Two hours of slack also covers a refill that runs late.
MIN_HORIZON_HOURS = 26


def scheduler_lock_name() -> str:
    """Name of the advisory lock that marks the live scheduler.

    PostgreSQL already scopes advisory locks to one database; the database
    name is kept in the name anyway (it was needed under MySQL, whose GET_LOCK
    names were server-wide), so a log line says which app's lock it is.
    """
    database = settings.database_url.rsplit("/", 1)[-1].split("?", 1)[0]
    return f"smp-scheduler:{database}"[:64]


def job_id_for(post_id: int) -> str:
    return f"{JOB_PREFIX}{post_id}"


@dataclass
class Heartbeat:
    """What the dashboard shows to prove the scheduler is alive.

    Without a poll loop an idle scheduler and a dead one look identical from
    the outside, so this is the only liveness signal there is.
    """

    started_at: datetime | None = None
    last_wake: datetime | None = None
    last_wake_reason: str | None = None
    next_wake: datetime | None = None
    scheduled_jobs: int = 0
    running: bool = False


class SchedulerService:
    def __init__(self) -> None:
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        self.heartbeat = Heartbeat()
        #: Posts currently being sent, so shutdown can wait for them.
        self._in_flight: set[asyncio.Task] = set()
        #: Held open for the life of the process; see _acquire_lock.
        self._lock_conn: AsyncConnection | None = None

    # --- Lifecycle ---

    async def start(self) -> None:
        self.scheduler.start()
        self.heartbeat.started_at = utcnow()
        self.heartbeat.running = True

        # The one recurring job in the system: pull the next horizon of posts
        # into the scheduler and catch anything that was missed.
        self.scheduler.add_job(
            self._refill_job,
            CronTrigger(
                hour=settings.scheduler_refill_hour,
                minute=0,
                timezone=settings.app_timezone,
            ),
            id=REFILL_JOB_ID,
            replace_existing=True,
            misfire_grace_time=3600,
        )

        # Only the process holding the lock may reclaim: 'processing' means a
        # previous life of *this* process only if no other one is running.
        if await self._acquire_lock():
            await self.reclaim_abandoned()

        await self.rehydrate()

        # A delete job that a restart lost. Not behind the lock: deleting the
        # photos of a post that is already posted is safe in any process.
        try:
            async with SessionLocal() as session:
                await posting_service.sweep_posted_media(
                    session, older_than_seconds=settings.post_media_delete_delay_seconds
                )
        except Exception:
            logger.exception("Could not sweep posted media at startup.")

        # Readings a restart lost (their jobs were in memory). A few minutes
        # out, so starting up is not held back by a round of API calls.
        self.scheduler.add_job(
            self._engagement_pass,
            DateTrigger(run_date=aware_utcnow() + timedelta(minutes=ENGAGEMENT_STARTUP_DELAY_MINUTES)),
            id=ENGAGEMENT_JOB_ID,
            replace_existing=True,
            misfire_grace_time=3600,
        )

        logger.info(
            "Scheduler started: %d post job(s) registered, next wake %s",
            self.heartbeat.scheduled_jobs,
            self.heartbeat.next_wake,
        )

    async def stop(self) -> None:
        if self.scheduler.running:
            # pause() first so no further post starts, then let the ones
            # already sending finish. Order matters: shutdown() cancels them.
            self.scheduler.pause()
            await self._drain()
            self.scheduler.shutdown(wait=False)
        await self._release_lock()
        self.heartbeat.running = False
        logger.info("Scheduler stopped.")

    async def _acquire_lock(self) -> bool:
        """Take the scheduler lock, or report that another process holds it.

        Guards ``reclaim_abandoned``, which is only safe while this is the one
        scheduler running. It is not a theoretical concern: uvicorn runs the
        whole lifespan *before* it binds its socket, so a second instance that
        cannot even start -- the port already taken -- still reached the
        reclaim and handed a mid-send post back to 'pending'.

        An advisory lock rather than a pidfile because the database already
        knows when a process dies: a session-level advisory lock belongs to
        the connection, and PostgreSQL drops it when the connection goes, so a
        SIGKILLed scheduler leaves nothing to clean up. The connection is kept
        open for exactly that reason -- close it and the lock goes with it.

        A connection of its own, not a session: a session hands its connection
        back to the pool on commit, and the lock would go with it to whatever
        request took that connection next. The transaction is committed at once
        (the lock outlives it), so the connection never sits "idle in
        transaction" for the life of the process.

        Not acquiring is not fatal. The scheduler still runs; it just does not
        reclaim, which leaves the guarantee that held before the reclaim
        existed: claim() is a conditional UPDATE, so only one process can fire
        any given post.
        """
        # SessionLocal's engine, not database.engine: the tests point
        # SessionLocal at their own database and the lock must follow it.
        engine = SessionLocal.kw["bind"]
        try:
            conn = await engine.connect()
        except Exception:
            logger.exception("Could not take the scheduler lock; skipping reclaim")
            return False
        try:
            # The server must never close this connection for sitting idle:
            # the lock would go with it. Off is PostgreSQL's default, but a
            # server or role setting could change that.
            await conn.execute(text("SET idle_session_timeout = 0"))
            held = (
                await conn.execute(
                    text("SELECT pg_try_advisory_lock(:k1, hashtext(:name))"),
                    {"k1": LOCK_CLASS_KEY, "name": scheduler_lock_name()},
                )
            ).scalar_one()
            await conn.commit()
        except Exception:
            logger.exception("Could not take the scheduler lock; skipping reclaim")
            await conn.close()
            return False

        if not held:
            logger.error(
                "Another process holds %s, so this one will not reclaim posts "
                "left mid-send. Two schedulers are running; that is not what "
                "this app is built for -- see the systemd unit.",
                scheduler_lock_name(),
            )
            await conn.close()
            return False

        self._lock_conn = conn
        return True

    async def _verify_lock(self) -> bool:
        """Check the lock is still ours, and say so loudly if it is not.

        A connection kept open is not a guarantee: a database restart, a
        dropped network or an admin's pg_terminate_backend all end it, and the
        lock goes with it without a word. Without this the process goes on
        believing it holds a lock it lost, which is worse than never having
        taken one -- it is the reclaim guard silently switching itself off.
        """
        if self._lock_conn is None:
            return False

        try:
            # The two-key form is stored as classid / objid / objsubid = 2,
            # objid being the second key's 32 bits read as an unsigned oid.
            ours = (
                await self._lock_conn.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks"
                        " WHERE locktype = 'advisory' AND granted"
                        " AND pid = pg_backend_pid() AND objsubid = 2"
                        " AND classid = CAST(:k1 AS oid)"
                        " AND objid = CAST(hashtext(:name)::bigint"
                        " & 4294967295 AS oid))"
                    ),
                    {"k1": LOCK_CLASS_KEY, "name": scheduler_lock_name()},
                )
            ).scalar_one()
            await self._lock_conn.commit()
        except Exception:
            logger.exception("Lost the connection holding the scheduler lock")
            ours = None

        if ours:
            return True

        logger.error(
            "The scheduler lock %s is no longer held by this process. Posts "
            "left mid-send will not be reclaimed until it is taken again.",
            scheduler_lock_name(),
        )
        await self._discard_lock_conn()
        return False

    async def _discard_lock_conn(self) -> None:
        if self._lock_conn is None:
            return
        try:
            await self._lock_conn.close()
        except Exception:  # pragma: no cover - the connection may be gone
            logger.warning("Could not close the lock connection cleanly.")
        finally:
            self._lock_conn = None

    async def _release_lock(self) -> None:
        if self._lock_conn is None:
            return
        try:
            await self._lock_conn.execute(
                text("SELECT pg_advisory_unlock(:k1, hashtext(:name))"),
                {"k1": LOCK_CLASS_KEY, "name": scheduler_lock_name()},
            )
            await self._lock_conn.commit()
        except Exception:  # pragma: no cover - the connection may already be gone
            logger.warning("Could not release the scheduler lock cleanly.")
        finally:
            await self._discard_lock_conn()

    async def _drain(self, timeout: float = SHUTDOWN_DRAIN_SECONDS) -> None:
        """Let posts that are mid-send finish before the process goes away.

        Not ``scheduler.shutdown(wait=True)``: AsyncIOExecutor.shutdown ignores
        the flag ("no way to honor wait=True without converting this method
        into a coroutine method") and cancels its pending futures either way.
        A cancelled _fire raises inside the CancelledError-blind `except
        Exception`, so the post stays 'processing' -- recoverable at the next
        startup, but a restart mid-send should not need recovering from.
        """
        if not self._in_flight:
            return

        logger.info("Waiting for %d post(s) mid-send...", len(self._in_flight))
        _done, pending = await asyncio.wait(set(self._in_flight), timeout=timeout)
        if pending:
            logger.warning(
                "%d post(s) still sending after %ss. They will be reclaimed at "
                "the next startup and re-attempted.",
                len(pending),
                timeout,
            )

    # --- Registration ---

    def register(self, post_id: int, when: datetime) -> None:
        """Register (or move) the one-shot job for a post."""
        run_date = to_aware_utc(when)
        now = aware_utcnow()
        if run_date <= now:
            # Already due: run as soon as the loop is free.
            run_date = now + timedelta(seconds=1)

        # Drop any existing job first. replace_existing only consults the
        # jobstore, and a scheduler that has not started yet keeps jobs in a
        # separate pending list where duplicates would accumulate silently.
        self.unregister(post_id)

        self.scheduler.add_job(
            self._fire,
            DateTrigger(run_date=run_date),
            args=[post_id],
            id=job_id_for(post_id),
            replace_existing=True,
            # The post's own misfire handling lives in _rehydrate_one; this
            # only covers a job the running process was too busy to start.
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        self._refresh_heartbeat()
        logger.debug("Post %s scheduled for %s", post_id, run_date)

    def schedule_media_cleanup(self, post_id: int, delay: float | None = None) -> None:
        """Delete a posted post's photos ``delay`` seconds from now."""
        if delay is None:
            delay = settings.post_media_delete_delay_seconds
        self.scheduler.add_job(
            self._cleanup_media,
            DateTrigger(run_date=aware_utcnow() + timedelta(seconds=delay)),
            args=[post_id],
            id=f"{MEDIA_JOB_PREFIX}{post_id}",
            replace_existing=True,
            misfire_grace_time=3600,
        )
        logger.debug("Post %s: photos will be deleted in %ss", post_id, delay)

    def schedule_metrics(self, later: list[tuple[int, datetime]]) -> None:
        """One-shot readings for the checkpoints due before the next pass."""
        for published_id, when in later:
            self.scheduler.add_job(
                self._read_metrics,
                DateTrigger(run_date=to_aware_utc(when)),
                args=[published_id],
                id=f"{METRICS_JOB_PREFIX}{published_id}",
                replace_existing=True,
                misfire_grace_time=6 * 3600,
            )

    async def _read_metrics(self, published_id: int) -> None:
        """Never raises: a missed reading is taken by the next daily pass."""
        try:
            from hub.posting.services import engagement_service

            await engagement_service.read_one(published_id)
        except Exception:
            logger.exception("Could not read the numbers of published post %s", published_id)

    async def _engagement_pass(self) -> None:
        """Readings that are due, matching the accounts, and the next jobs.

        Rides on the daily refill, like token renewal, rather than a loop of
        its own. Imported here: it reaches the platform registry.
        """
        try:
            from hub.posting.services import engagement_service

            _report, later = await engagement_service.daily()
            self.schedule_metrics(later)
        except Exception:
            logger.exception("The engagement pass failed; posting is unaffected")
        # After the readings, so a test whose 7-day reading just came in closes today.
        try:
            from hub.posting import database
            from hub.posting.services import ab_tests

            async with database.SessionLocal() as session:
                closed = await ab_tests.close_due(session, utcnow())
            if closed:
                logger.info("Closed %d A/B test(s): %s", len(closed), closed)
        except Exception:
            logger.exception("Closing finished A/B tests failed; posting is unaffected")

    async def _cleanup_media(self, post_id: int) -> None:
        """Never raises: a file that cannot be deleted is housekeeping's."""
        try:
            async with SessionLocal() as session:
                await posting_service.clear_post_media(session, post_id)
        except Exception:
            logger.exception("Could not remove the photos of post %s", post_id)

    def unregister(self, post_id: int) -> None:
        try:
            self.scheduler.remove_job(job_id_for(post_id))
            logger.debug("Post %s unscheduled", post_id)
        except JobLookupError:
            pass  # Outside the horizon or already fired.
        self._refresh_heartbeat()

    def is_registered(self, post_id: int) -> bool:
        return self.scheduler.get_job(job_id_for(post_id)) is not None

    def registered_post_ids(self) -> set[int]:
        return {
            int(job.id[len(JOB_PREFIX) :])
            for job in self.scheduler.get_jobs()
            if job.id.startswith(JOB_PREFIX)
        }

    def _refresh_heartbeat(self) -> None:

        all_jobs = self.scheduler.get_jobs()
        self.heartbeat.scheduled_jobs = sum(
            1 for job in all_jobs if job.id.startswith(JOB_PREFIX)
        )

        # Includes the daily refill, so "next wake" is genuinely the next time
        # this process does anything at all.
        #
        # getattr, not attribute access: APScheduler only gives a Job a
        # next_run_time once it has been added to a *running* scheduler. Jobs
        # queued before start() lack the attribute entirely, and reading it
        # directly would raise inside whatever called register().
        run_times = [
            run_time
            for run_time in (getattr(job, "next_run_time", None) for job in all_jobs)
            if run_time is not None
        ]
        self.heartbeat.next_wake = (
            min(run_times).astimezone(UTC).replace(tzinfo=None)
            if run_times
            else None
        )

    # --- Rehydration ---

    async def reclaim_abandoned(self) -> int:
        """Return posts abandoned mid-send to 'pending'. Startup only.

        ``claim()`` commits 'processing' before the first network call, and
        nothing else ever moves a row out of that state: ``rehydrate`` looks
        only at 'pending'. So a process that dies -- or is restarted -- between
        the claim and the final status leaves a row no code path will ever look
        at again. For a series head that is worse than one lost post: the
        successor is only inserted once a fire completes, so the series stops
        for good, silently.

        Safe because the app runs exactly one scheduler process (see the
        systemd unit and scripts/devserver.sh), which means nothing can be
        genuinely in flight while this runs at startup -- and because
        ``already_succeeded()`` skips any platform whose post_log row says it
        has already gone out. Deliberately *not* called from the daily refill,
        where a post really could be mid-send.
        """
        async with SessionLocal() as session:
            result = await session.execute(
                update(ScheduledPost)
                .where(ScheduledPost.status == "processing")
                .values(status="pending")
            )
            await session.commit()

        count = result.rowcount
        if count:
            logger.warning(
                "Reclaimed %d post(s) left mid-send by a previous run; they "
                "will be re-attempted, skipping any platform already logged "
                "as successful.",
                count,
            )
        return count

    async def rehydrate(self) -> dict[str, int]:
        """Rebuild the job set from the database.

        Run at startup and at every refill. Posts overdue by more than
        MISFIRE_GRACE_HOURS are skipped rather than fired, so a droplet that
        was down for a week does not dump a week of posts at once.
        """
        horizon = utcnow() + timedelta(
            hours=max(settings.scheduler_horizon_hours, MIN_HORIZON_HOURS)
        )
        counts = {"scheduled": 0, "fired_late": 0, "skipped": 0, "resumed": 0}

        async with SessionLocal() as session:
            rows = (
                await session.execute(
                    select(ScheduledPost)
                    .where(
                        ScheduledPost.status == "pending",
                        ScheduledPost.scheduled_time <= horizon,
                    )
                    .order_by(ScheduledPost.scheduled_time)
                )
            ).scalars().all()

            grace = timedelta(hours=settings.misfire_grace_hours)
            now = utcnow()
            # Successors created below. They are live jobs but are not in
            # `rows`, so the stale-job sweep at the end must know about them.
            resumed_ids: set[int] = set()

            for post in rows:
                overdue_by = now - post.scheduled_time

                if overdue_by > grace:
                    post.status = "skipped"
                    post.error_message = (
                        f"Missed its slot by {_format_delta(overdue_by)}, which is "
                        f"beyond the {settings.misfire_grace_hours}h grace window. "
                        "Skipped rather than posted late."
                    )
                    counts["skipped"] += 1
                    logger.warning(
                        "Post %s skipped: overdue by %s",
                        post.id,
                        _format_delta(overdue_by),
                    )
                    self.unregister(post.id)

                    # A series only advances when one of its rows fires, so
                    # skipping the head would otherwise end it for good -- two
                    # hours of downtime would silently stop a daily schedule
                    # forever, with nothing to show why.
                    if post.recurrence:
                        successor = await self.materialise_next(session, post)
                        if successor is not None:
                            resumed_ids.add(successor.id)
                            counts["resumed"] += 1
                        # Cleared whether or not a successor was made: retrying
                        # a skipped post fires it, and a head that still held a
                        # recurrence would materialise a second successor and
                        # fork the series in two.
                        post.recurrence = None
                    continue

                self.register(post.id, post.scheduled_time)
                if overdue_by.total_seconds() > 0:
                    counts["fired_late"] += 1
                else:
                    counts["scheduled"] += 1

            # Any post that is no longer pending should not still hold a job
            # (it may have been cancelled in another process, or by a sweep).
            live_ids = {p.id for p in rows} | resumed_ids
            for stale_id in self.registered_post_ids() - live_ids:
                self.unregister(stale_id)

            if counts["skipped"]:
                await session.commit()

        self._refresh_heartbeat()
        return counts

    async def _refill_job(self) -> None:
        self.heartbeat.last_wake = utcnow()
        self.heartbeat.last_wake_reason = "horizon refill"

        # The one regular wake this process has, so it is where the lock gets
        # checked. Re-taking it matters: whatever dropped it may be long gone.
        #
        # Not conditioned on already holding one. _verify_lock discards the
        # session it just found dead, and a startup that lost the race never
        # had one -- both leave _lock_conn None, which is precisely when
        # there is something to retake. _acquire_lock is a no-op that returns
        # False if another process still holds it.
        if not await self._verify_lock():
            await self._acquire_lock()

        counts = await self.rehydrate()
        logger.info(
            "Horizon refill: %d scheduled, %d overdue-but-in-grace, %d skipped, "
            "%d series resumed",
            counts["scheduled"],
            counts["fired_late"],
            counts["skipped"],
            counts["resumed"],
        )

        # Renewing expiring platform tokens rides on this wake rather than
        # getting a loop of its own. Imported here: token_refresh reaches the
        # platform registry, which the scheduler has no other need for.
        try:
            from hub.posting.services import token_refresh

            outcomes = await token_refresh.refresh_due_tokens()
            if outcomes:
                logger.info("Token refresh: %s", outcomes)
            # Then ask Meta how long the rest have left, so the dashboard's
            # warning comes from the platform, not a remembered date.
            checked = await token_refresh.check_tokens()
            if checked:
                logger.info("Token check: %s", checked)
        except Exception:
            logger.exception("Token refresh failed; posting is unaffected")

        await self._engagement_pass()

    # --- Firing ---

    async def claim(self, session, post_id: int) -> ScheduledPost | None:
        """Atomically take ownership of a post, or return None.

        A conditional UPDATE, not SELECT ... FOR UPDATE: the row lock is taken
        and released in one statement, so no database lock is held across the
        network calls to the platforms that follow. Two schedulers racing for
        the same row means exactly one sees rowcount 1.
        """
        result = await session.execute(
            update(ScheduledPost)
            .where(ScheduledPost.id == post_id, ScheduledPost.status == "pending")
            .values(status="processing")
        )
        await session.commit()

        if result.rowcount != 1:
            return None

        return await session.get(ScheduledPost, post_id)

    async def _fire(self, post_id: int) -> None:
        """Run one due post. Never raises -- a failure here must not kill the
        scheduler thread or leave the row stuck in 'processing'."""
        self.heartbeat.last_wake = utcnow()
        self.heartbeat.last_wake_reason = f"post {post_id}"
        self._refresh_heartbeat()

        task = asyncio.current_task()
        if task is not None:
            self._in_flight.add(task)

        try:
            async with SessionLocal() as session:
                post = await self.claim(session, post_id)
                if post is None:
                    logger.info(
                        "Post %s was not claimable (cancelled, or already "
                        "taken); nothing to do.",
                        post_id,
                    )
                    return
                await self.run_claimed(session, post)

        except Exception:
            logger.exception("Unhandled error while firing post %s", post_id)
        finally:
            if task is not None:
                self._in_flight.discard(task)
            self._refresh_heartbeat()

    async def run_claimed(
        self, session, post: ScheduledPost, *, force_dry_run: bool = False
    ) -> posting_service.PostOutcome | None:
        """Send a post already claimed, then do what follows. Never raises.

        The one path for the scheduler, Compose's "post now" and the Retry
        button alike. Those two used to call execute_post themselves and
        dropped what came after it: a retry put the post back to 'pending'
        with no job (so the next refill found it hours overdue and skipped
        it), and "post now" on a repeating post made its successor while the
        retry was still to come -- which then made a second one.

        Returns None when the run raised; the post is then marked failed and
        its series still moves on, since a series only advances when its head
        finishes and a crash here used to end it for good.
        """
        post_id = post.id
        recurrence = post.recurrence
        try:
            outcome = await posting_service.execute_post(
                session, post, force_dry_run=force_dry_run
            )
        except Exception:
            logger.exception("Post %s: posting raised; marking failed", post_id)
            outcome = None
            try:
                # The session may be mid-transaction after a database error;
                # without this the write below raises too and the row stays
                # 'processing' until a restart.
                await session.rollback()
                post = await session.get(ScheduledPost, post_id, populate_existing=True)
                if post is None:
                    return None
                post.status = "failed"
                post.error_message = (
                    "The posting run raised an unexpected error. See the logs."
                )
                await session.commit()
            except Exception:
                logger.exception("Post %s: could not record the failure", post_id)
                return None

        # A retry puts the post back to pending at a later time; give it its
        # job back. The series waits: it moves on when this post is finished.
        if outcome is not None and outcome.status == "pending" and outcome.retry_scheduled_for:
            self.register(post_id, outcome.retry_scheduled_for)
            return outcome

        if recurrence:
            await self.materialise_next(
                session,
                post,
                sent=outcome is not None and outcome.status in ("posted", "partial"),
            )
        return outcome

    async def materialise_next(
        self, session, post: ScheduledPost, *, sent: bool = False
    ) -> ScheduledPost | None:
        """Insert the next occurrence of a recurring series.

        The next time is computed from now, not from the slot that just fired,
        so a series that was paused or missed resumes at its next real
        occurrence instead of trying to catch up on a backlog. A schedule's
        series asks its schedule instead (``sent`` says whether this one went
        out), which also knows when the schedule has reached its end.

        Nothing is made for a row that already handed its series on, nor for a
        schedule whose page made a new head while this one was mid-send (it
        could not see a 'processing' row): either would leave two heads.
        """
        if (post.options or {}).get(SERIES_HANDED_ON):
            logger.info("Post %s already handed its series on; nothing to add.", post.id)
            return None
        if post.schedule_id is not None:
            # Imported here: automation_service imports this module.
            from hub.posting.services import automation_service

            next_time = await automation_service.continue_series(session, post, sent=sent)
            if next_time is None:
                logger.info("Schedule %s has nothing further after post %s.", post.schedule_id, post.id)
                return None
            head = await automation_service.find_managed_series(session, post.schedule_id)
            if head is not None and head.id != post.id:
                logger.info(
                    "Schedule %s already has post %s as its next run; post %s adds none.",
                    post.schedule_id, head.id, post.id,
                )
                await self._mark_handed_on(session, post)
                return None
        else:
            next_time = next_occurrence(post.recurrence)
        if next_time is None:
            logger.error(
                "Post %s has an unusable recurrence %r; the series stops here.",
                post.id,
                post.recurrence,
            )
            return None

        successor = ScheduledPost(
            user_id=post.user_id,
            source=post.source,
            content_type=post.content_type,
            # Deliberately not copied: a recurring series picks a fresh quote
            # each time it fires.
            quote_id=None,
            video_id=post.video_id,
            custom_text=post.custom_text,
            custom_headline=post.custom_headline,
            platforms=post.platforms,
            options=post.options,
            scheduled_time=next_time,
            recurrence=post.recurrence,
            cooldown_days=post.cooldown_days,
            max_retries=post.max_retries,
            status="pending",
            schedule_id=post.schedule_id,
        )
        session.add(successor)
        await self._mark_handed_on(session, post)

        self.register(successor.id, successor.scheduled_time)
        logger.info(
            "Series from post %s continues as post %s at %s",
            post.id,
            successor.id,
            next_time,
        )
        return successor

    @staticmethod
    async def _mark_handed_on(session, post: ScheduledPost) -> None:
        """Commit, with ``post`` marked as no longer its series' head.

        Marked after the successor copied the options, so the mark stays on
        this row alone.
        """
        post.options = {**(post.options or {}), SERIES_HANDED_ON: True}
        await session.commit()


def _format_delta(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"


#: The app uses one scheduler, started and stopped by the FastAPI lifespan.
scheduler_service = SchedulerService()
