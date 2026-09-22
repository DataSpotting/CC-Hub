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

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from croniter import CroniterBadCronError, croniter
from sqlalchemy import select, update

from app.config import settings
from app.database import SessionLocal
from app.models import ScheduledPost
from app.timeutils import aware_utcnow, to_aware_utc, to_local, to_utc, utcnow
from services import posting_service

logger = logging.getLogger(__name__)

JOB_PREFIX = "post:"
REFILL_JOB_ID = "horizon-refill"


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

        await self.rehydrate()
        logger.info(
            "Scheduler started: %d post job(s) registered, next wake %s",
            self.heartbeat.scheduled_jobs,
            self.heartbeat.next_wake,
        )

    async def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        self.heartbeat.running = False
        logger.info("Scheduler stopped.")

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

    async def rehydrate(self) -> dict[str, int]:
        """Rebuild the job set from the database.

        Run at startup and at every refill. Posts overdue by more than
        MISFIRE_GRACE_HOURS are skipped rather than fired, so a droplet that
        was down for a week does not dump a week of posts at once.
        """
        horizon = utcnow() + timedelta(hours=settings.scheduler_horizon_hours)
        counts = {"scheduled": 0, "fired_late": 0, "skipped": 0}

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
                    continue

                self.register(post.id, post.scheduled_time)
                if overdue_by.total_seconds() > 0:
                    counts["fired_late"] += 1
                else:
                    counts["scheduled"] += 1

            # Any post that is no longer pending should not still hold a job
            # (it may have been cancelled in another process, or by a sweep).
            live_ids = {p.id for p in rows}
            for stale_id in self.registered_post_ids() - live_ids:
                self.unregister(stale_id)

            if counts["skipped"]:
                await session.commit()

        self._refresh_heartbeat()
        return counts

    async def _refill_job(self) -> None:
        self.heartbeat.last_wake = utcnow()
        self.heartbeat.last_wake_reason = "horizon refill"
        counts = await self.rehydrate()
        logger.info(
            "Horizon refill: %d scheduled, %d overdue-but-in-grace, %d skipped",
            counts["scheduled"],
            counts["fired_late"],
            counts["skipped"],
        )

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

                recurrence = post.recurrence
                try:
                    outcome = await posting_service.execute_post(session, post)
                except Exception:
                    logger.exception("Post %s: posting raised; marking failed", post_id)
                    post.status = "failed"
                    post.error_message = (
                        "The posting run raised an unexpected error. See the logs."
                    )
                    await session.commit()
                    return

                # A retry puts the post back to pending at a later time; give
                # it its job back.
                if outcome.status == "pending" and outcome.retry_scheduled_for:
                    self.register(post_id, outcome.retry_scheduled_for)
                    return

                if recurrence:
                    await self.materialise_next(session, post)

        except Exception:
            logger.exception("Unhandled error while firing post %s", post_id)
        finally:
            self._refresh_heartbeat()

    async def materialise_next(
        self, session, post: ScheduledPost
    ) -> ScheduledPost | None:
        """Insert the next occurrence of a recurring series.

        The next time is computed from now, not from the slot that just fired,
        so a series that was paused or missed resumes at its next real
        occurrence instead of trying to catch up on a backlog.
        """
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
        )
        session.add(successor)
        await session.commit()

        self.register(successor.id, successor.scheduled_time)
        logger.info(
            "Series from post %s continues as post %s at %s",
            post.id,
            successor.id,
            next_time,
        )
        return successor


#: Marks a recurrence as a list of daily times rather than a cron expression.
SLOTS_PREFIX = "@slots "


def format_slots(slots: list[str]) -> str:
    """Build a slot recurrence from ``["09:00", "12:00"]``."""
    return SLOTS_PREFIX + ",".join(slots)


def parse_slots(expression: str | None) -> list[tuple[int, int]] | None:
    """Parse a slot recurrence into sorted (hour, minute) pairs.

    Returns None when the expression is not a slot list, which is how callers
    tell the two recurrence kinds apart.

    Slot lists exist because cron cannot express an arbitrary set of times:
    "0,30 9,12 * * *" means the cross-product 9:00, 9:30, 12:00, 12:30, so
    there is no cron that fires at 9:00 and 12:30 and nothing else. A daily
    schedule built from time slots in the UI needs to mean exactly the slots
    chosen.
    """
    if not expression or not expression.startswith(SLOTS_PREFIX):
        return None

    parsed: set[tuple[int, int]] = set()
    for piece in expression[len(SLOTS_PREFIX) :].split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            hour_text, minute_text = piece.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except ValueError:
            logger.error("Bad time slot %r in %r", piece, expression)
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            logger.error("Time slot %r is out of range in %r", piece, expression)
            return None
        parsed.add((hour, minute))

    return sorted(parsed) or None


def _next_slot_occurrence(
    slots: list[tuple[int, int]], after: datetime | None
) -> datetime | None:
    """Next daily slot strictly after ``after``, as naive UTC.

    Works on naive local wall-clock time for the same reason the cron path
    does: 9am has to stay 9am across a DST change, so the offset is applied
    only once the calendar date and time are settled.
    """
    base_local = _local_wall_clock(after)

    # Today, then tomorrow -- two days is always enough for a daily list.
    for day_offset in (0, 1):
        day = (base_local + timedelta(days=day_offset)).date()
        for hour, minute in slots:
            candidate = datetime.combine(day, time(hour=hour, minute=minute))
            if candidate > base_local:
                return to_utc(candidate)

    return None


def next_occurrence(
    expression: str | None, *, after: datetime | None = None
) -> datetime | None:
    """Next fire time for a recurrence, as naive UTC.

    Accepts a cron expression or a slot list ("@slots 09:00,12:00"). Both are
    evaluated in APP_TIMEZONE, because "9am" means 9am where the operator
    lives -- and should keep meaning that across a DST change.
    """
    if not expression:
        return None

    slots = parse_slots(expression)
    if slots is not None:
        return _next_slot_occurrence(slots, after)

    try:
        iterator = croniter(expression, _local_wall_clock(after))
        return to_utc(iterator.get_next(datetime))
    except (CroniterBadCronError, ValueError, KeyError) as exc:
        logger.error("Bad cron expression %r: %s", expression, exc)
        return None


def preview_occurrences(expression: str | None, count: int = 5) -> list[datetime]:
    """The next N fire times, as naive UTC. Used by the Automation page."""
    if not expression:
        return []

    slots = parse_slots(expression)
    if slots is not None:
        results: list[datetime] = []
        cursor: datetime | None = None
        for _ in range(count):
            nxt = _next_slot_occurrence(slots, cursor)
            if nxt is None:
                break
            results.append(nxt)
            cursor = nxt
        return results

    try:
        iterator = croniter(expression, _local_wall_clock())
        return [to_utc(iterator.get_next(datetime)) for _ in range(count)]
    except (CroniterBadCronError, ValueError, KeyError) as exc:
        logger.error("Bad cron expression %r: %s", expression, exc)
        return []


def describe_recurrence(expression: str | None) -> str:
    """A human-readable summary, for the UI."""
    if not expression:
        return "One-off"

    slots = parse_slots(expression)
    if slots is not None:
        times = ", ".join(_format_slot(h, m) for h, m in slots)
        count = len(slots)
        return f"{count} a day at {times}"

    return f"cron: {expression}"


def _format_slot(hour: int, minute: int) -> str:
    suffix = "am" if hour < 12 else "pm"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute:02d}{suffix}"


def _local_wall_clock(after: datetime | None = None) -> datetime:
    """Local time as a *naive* wall-clock reading, for croniter.

    croniter must be given a naive datetime here. Handed an aware one it does
    absolute-duration arithmetic across a DST transition, so "0 9 * * *"
    advancing over the November fall-back lands on 10:00 rather than 9:00.
    Naive input makes it do calendar arithmetic -- "the next 9 o'clock" -- and
    to_utc then applies whichever offset is in force on that date, which is
    what a daily 9am schedule means.
    """
    return to_local(after or utcnow()).replace(tzinfo=None)


def is_valid_recurrence(expression: str | None) -> bool:
    """True for a usable cron expression or slot list."""
    if not expression:
        return False

    if expression.startswith(SLOTS_PREFIX):
        return parse_slots(expression) is not None

    try:
        croniter(expression)
        return True
    except (CroniterBadCronError, ValueError, KeyError):
        return False


#: Kept for callers that specifically mean a cron expression.
is_valid_cron = is_valid_recurrence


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
