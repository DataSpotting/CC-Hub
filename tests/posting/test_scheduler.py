"""Scheduler: job lifecycle, claiming, misfire handling and cron semantics."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from hub.posting.config import settings
from hub.posting.models import ScheduledPost
from hub.posting.services.recurrence import (
    is_valid_recurrence,
    next_occurrence,
    preview_occurrences,
)
from hub.posting.services.scheduler_service import SchedulerService, job_id_for
from hub.posting.timeutils import to_aware_utc, to_local, to_utc, utcnow


@pytest.fixture
def scheduler():
    """A scheduler that is never started.

    Registration, removal and bookkeeping are all synchronous, so nothing here
    needs a running scheduler -- and not starting one keeps the tests from
    firing real jobs.
    """
    return SchedulerService()


async def make_post(session, *, when=None, **kwargs) -> ScheduledPost:
    defaults = {
        "source": "manual",
        "content_type": "custom_text",
        "custom_text": "Scheduled text.",
        "custom_headline": "Title",
        "platforms": {"bluesky": {}},
        "scheduled_time": when or (utcnow() + timedelta(hours=2)),
        "status": "pending",
        "cooldown_days": 180,
        "max_retries": 3,
    }
    defaults.update(kwargs)
    post = ScheduledPost(**defaults)
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


# --- job lifecycle ---


async def test_register_creates_a_job(session, scheduler):
    post = await make_post(session)
    scheduler.register(post.id, post.scheduled_time)

    assert scheduler.is_registered(post.id)
    assert scheduler.registered_post_ids() == {post.id}
    assert scheduler.heartbeat.scheduled_jobs == 1


async def test_register_twice_moves_the_job_rather_than_duplicating(session, scheduler):
    post = await make_post(session)
    scheduler.register(post.id, post.scheduled_time)
    later = post.scheduled_time + timedelta(hours=5)
    scheduler.register(post.id, later)

    assert len(scheduler.registered_post_ids()) == 1
    job = scheduler.scheduler.get_job(job_id_for(post.id))
    # to_aware_utc, not to_utc: `later` is already UTC as stored, and to_utc
    # would read it as a local wall-clock time and shift it.
    assert job.trigger.run_date == to_aware_utc(later)


async def test_unregister_removes_the_job(session, scheduler):
    post = await make_post(session)
    scheduler.register(post.id, post.scheduled_time)
    scheduler.unregister(post.id)

    assert not scheduler.is_registered(post.id)
    assert scheduler.heartbeat.scheduled_jobs == 0


def test_unregistering_an_unknown_job_is_harmless(scheduler):
    scheduler.unregister(99999)  # must not raise


async def test_a_past_time_is_scheduled_immediately_not_dropped(session, scheduler):
    post = await make_post(session, when=utcnow() - timedelta(minutes=5))
    scheduler.register(post.id, post.scheduled_time)

    job = scheduler.scheduler.get_job(job_id_for(post.id))
    assert job is not None
    assert job.trigger.run_date > datetime.now(job.trigger.run_date.tzinfo)


async def test_heartbeat_survives_jobs_queued_before_start(session, scheduler):
    """Regression: APScheduler only sets next_run_time once the scheduler is
    running, so reading it directly raised AttributeError here."""
    post = await make_post(session)
    scheduler.register(post.id, post.scheduled_time)  # must not raise
    assert scheduler.heartbeat.scheduled_jobs == 1


# --- claiming ---


async def test_claim_marks_the_post_processing(session, scheduler):
    post = await make_post(session, when=utcnow())
    claimed = await scheduler.claim(session, post.id)

    assert claimed is not None
    assert claimed.status == "processing"


async def test_a_post_can_only_be_claimed_once(session, scheduler):
    """The guarantee against double-posting."""
    post = await make_post(session, when=utcnow())

    first = await scheduler.claim(session, post.id)
    second = await scheduler.claim(session, post.id)

    assert first is not None
    assert second is None, "the same post was claimed twice"


async def test_a_cancelled_post_cannot_be_claimed(session, scheduler):
    post = await make_post(session, when=utcnow(), status="cancelled")
    assert await scheduler.claim(session, post.id) is None


# --- rehydration and misfires ---


async def test_rehydrate_registers_pending_posts(session, scheduler):
    a = await make_post(session, when=utcnow() + timedelta(hours=1))
    b = await make_post(session, when=utcnow() + timedelta(hours=3))

    counts = await scheduler.rehydrate()

    assert counts["scheduled"] == 2
    assert scheduler.registered_post_ids() == {a.id, b.id}


async def test_rehydrate_ignores_posts_beyond_the_horizon(session, scheduler):
    soon = await make_post(session, when=utcnow() + timedelta(hours=1))
    await make_post(
        session,
        when=utcnow() + timedelta(hours=settings.scheduler_horizon_hours + 48),
    )

    await scheduler.rehydrate()
    assert scheduler.registered_post_ids() == {soon.id}


async def test_the_horizon_reaches_past_a_25_hour_day(session, scheduler, monkeypatch):
    """The refill is daily in local time: 25 hours apart when the clocks go
    back. A 24-hour horizon left that last hour unregistered until it was late."""
    monkeypatch.setattr(settings, "scheduler_horizon_hours", 24)
    late_in_the_long_day = await make_post(session, when=utcnow() + timedelta(hours=24, minutes=40))

    await scheduler.rehydrate()
    assert late_in_the_long_day.id in scheduler.registered_post_ids()


async def test_rehydrate_ignores_posts_that_are_not_pending(session, scheduler):
    await make_post(session, status="posted")
    await make_post(session, status="cancelled")

    counts = await scheduler.rehydrate()
    assert counts["scheduled"] == 0
    assert scheduler.registered_post_ids() == set()


async def test_a_slightly_overdue_post_is_still_fired(session, scheduler):
    """Inside the grace window, a missed post should still go out."""
    overdue = timedelta(hours=max(0, settings.misfire_grace_hours - 1), minutes=30)
    post = await make_post(session, when=utcnow() - overdue)

    counts = await scheduler.rehydrate()

    # rehydrate commits on its own connection; end this session's read
    # snapshot so the refresh below sees the committed state.
    await session.rollback()
    await session.refresh(post)
    assert post.status == "pending"
    assert counts["fired_late"] == 1
    assert scheduler.is_registered(post.id)


async def test_a_badly_overdue_post_is_skipped_not_fired(session, scheduler):
    """A droplet that was down must not dump a backlog on restart."""
    post = await make_post(
        session,
        when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3),
    )

    counts = await scheduler.rehydrate()

    await session.rollback()
    await session.refresh(post)
    assert post.status == "skipped"
    assert counts["skipped"] == 1
    assert not scheduler.is_registered(post.id)
    assert "grace window" in post.error_message


async def test_a_skipped_head_cannot_fork_the_series(session, scheduler):
    """Retrying a skipped post fires it, and a head that still carried its
    recurrence would materialise a second successor."""
    head = await make_post(
        session,
        recurrence="@slots 09:00",
        when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3),
    )

    await scheduler.rehydrate()
    await session.rollback()
    await session.refresh(head)

    assert head.recurrence is None


async def test_a_skipped_head_with_an_unusable_recurrence_ends_cleanly(
    session, scheduler
):
    head = await make_post(
        session,
        recurrence="not a schedule",
        when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3),
    )

    counts = await scheduler.rehydrate()

    await session.rollback()
    await session.refresh(head)
    assert head.status == "skipped"
    assert head.recurrence is None
    assert counts["resumed"] == 0

    pending = (
        (
            await session.execute(
                select(ScheduledPost).where(ScheduledPost.status == "pending")
            )
        )
        .scalars()
        .all()
    )
    assert pending == []


async def test_rehydrate_drops_jobs_whose_post_is_no_longer_pending(session, scheduler):
    post = await make_post(session, when=utcnow() + timedelta(hours=1))
    scheduler.register(post.id, post.scheduled_time)

    post.status = "cancelled"
    await session.commit()

    await scheduler.rehydrate()
    assert not scheduler.is_registered(post.id)


# --- posts abandoned mid-send ---


async def test_a_post_abandoned_mid_send_is_reclaimed(session, scheduler):
    """claim() commits 'processing' before the first network call.

    If the process dies there -- or is restarted -- nothing else ever moves the
    row: rehydrate only looks at 'pending'. Startup has to hand it back.
    """
    post = await make_post(session, when=utcnow() - timedelta(minutes=5))
    post.status = "processing"
    await session.commit()

    reclaimed = await scheduler.reclaim_abandoned()

    await session.rollback()
    await session.refresh(post)
    assert reclaimed == 1
    assert post.status == "pending"


async def test_a_reclaimed_post_gets_its_job_back(session, scheduler):
    post = await make_post(session, when=utcnow() - timedelta(minutes=5))
    post.status = "processing"
    await session.commit()

    await scheduler.reclaim_abandoned()
    await scheduler.rehydrate()

    assert scheduler.is_registered(post.id)


async def test_reclaim_leaves_finished_posts_alone(session, scheduler):
    """Only 'processing' is ambiguous. Everything else has a settled outcome."""
    settled = []
    for state in ("posted", "failed", "partial", "cancelled", "skipped", "pending"):
        post = await make_post(session)
        post.status = state
        settled.append((post, state))
    await session.commit()

    assert await scheduler.reclaim_abandoned() == 0

    await session.rollback()
    for post, state in settled:
        await session.refresh(post)
        assert post.status == state


async def test_an_abandoned_series_head_does_not_end_the_series(session, scheduler):
    """The failure this guards against is silent and permanent.

    A successor is only inserted once a fire completes, so a head stuck in
    'processing' means no pending head exists, the Automation page shows a
    schedule with nothing behind it, and the quote series never posts again.
    """
    head = await make_post(
        session,
        source="recurring_quote",
        content_type="quote",
        custom_text=None,
        recurrence="@slots 09:00,12:00,15:00,18:00",
        when=utcnow() - timedelta(minutes=5),
    )
    head.status = "processing"
    await session.commit()

    await scheduler.reclaim_abandoned()
    await scheduler.rehydrate()

    await session.rollback()
    await session.refresh(head)
    assert head.status == "pending"
    # Live again: it fires, and firing is what inserts the next occurrence.
    assert scheduler.is_registered(head.id)


async def test_shutdown_waits_for_a_post_that_is_mid_send(scheduler):
    """scheduler.shutdown(wait=True) cannot do this for us.

    AsyncIOExecutor.shutdown ignores the flag -- "no way to honor wait=True
    without converting this method into a coroutine method" -- and cancels its
    pending futures either way. A cancelled _fire raises CancelledError, which
    its `except Exception` cannot catch, so the post is left 'processing'.
    """
    finished = []

    async def slow_send():
        await asyncio.sleep(0.05)
        finished.append("sent")

    scheduler.scheduler.start()
    task = asyncio.create_task(slow_send())
    scheduler._in_flight.add(task)
    task.add_done_callback(scheduler._in_flight.discard)

    await scheduler.stop()

    assert finished == ["sent"], "shutdown cut off a post that was mid-send"
    assert not scheduler.heartbeat.running


async def test_shutdown_gives_up_rather_than_hanging_on_a_stuck_send(scheduler):
    """systemd SIGKILLs at TimeoutStopSec, so the drain has to end first.

    The post is not lost: it stays 'processing' and startup reclaims it.
    """
    stuck = asyncio.create_task(asyncio.sleep(30))
    scheduler._in_flight.add(stuck)
    scheduler.scheduler.start()

    started = asyncio.get_running_loop().time()
    await scheduler._drain(timeout=0.05)
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < 5, "shutdown blocked on a send that was never going to end"
    assert not stuck.done()
    stuck.cancel()
    scheduler.scheduler.shutdown(wait=False)


async def test_shutdown_is_quick_when_nothing_is_sending(scheduler):
    scheduler.scheduler.start()
    started = asyncio.get_running_loop().time()
    await scheduler.stop()
    assert asyncio.get_running_loop().time() - started < 1


# --- recurring series ---


async def test_materialise_next_creates_exactly_one_successor(session, scheduler):
    head = await make_post(
        session,
        content_type="quote",
        custom_text=None,
        recurrence="0 9,12,15,18 * * *",
        when=utcnow(),
    )
    head.status = "posted"
    head.quote_id = None
    await session.commit()

    successor = await scheduler.materialise_next(session, head)

    assert successor is not None
    assert successor.id != head.id
    assert successor.status == "pending"
    assert successor.recurrence == head.recurrence
    assert successor.cooldown_days == head.cooldown_days
    assert successor.scheduled_time > utcnow()
    # A series must pick a fresh quote each time, so nothing is pinned.
    assert successor.quote_id is None


async def test_a_broken_cron_ends_the_series_rather_than_looping(session, scheduler):
    head = await make_post(session, recurrence="not a cron", when=utcnow())
    assert await scheduler.materialise_next(session, head) is None


async def test_a_skipped_series_head_still_hands_on_to_its_successor(
    session, scheduler
):
    """Skipping the slot must not end the schedule.

    Only a fire creates the next occurrence, and a badly overdue head never
    fires -- so without this a droplet down longer than the grace window stops
    the series for good, which is the same silent failure as an abandoned head.
    """
    schedule = "@slots 09:00,12:00,15:00,18:00"
    head = await make_post(
        session,
        source="recurring_quote",
        content_type="quote",
        custom_text=None,
        recurrence=schedule,
        when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3),
    )

    counts = await scheduler.rehydrate()

    await session.rollback()
    await session.refresh(head)
    assert head.status == "skipped"

    successor = (
        (
            await session.execute(
                select(ScheduledPost).where(
                    ScheduledPost.status == "pending",
                    # Not head.recurrence: the skipped head's is cleared so a
                    # retry cannot fork the series, which would match nothing.
                    ScheduledPost.recurrence == schedule,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(successor) == 1
    assert successor[0].scheduled_time > utcnow()
    # The stale-job sweep runs after this and must not take the new job with it.
    assert scheduler.is_registered(successor[0].id)
    assert counts["skipped"] == 1
    assert counts["resumed"] == 1


async def test_a_skipped_one_off_post_creates_no_successor(session, scheduler):
    """Only a series hands on. A plain overdue post is simply skipped."""
    await make_post(
        session, when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3)
    )

    counts = await scheduler.rehydrate()

    assert counts["skipped"] == 1
    assert counts["resumed"] == 0
    total = (
        await session.execute(select(func.count()).select_from(ScheduledPost))
    ).scalar_one()
    assert total == 1


# --- cron semantics ---


def test_cron_validation():
    assert is_valid_recurrence("0 9 * * *")
    assert is_valid_recurrence("*/15 * * * *")
    assert not is_valid_recurrence("")
    assert not is_valid_recurrence(None)
    assert not is_valid_recurrence("not a cron")
    assert not is_valid_recurrence("99 99 * * *")


def test_preview_returns_increasing_times():
    times = preview_occurrences("0 9,12,15,18 * * *", 5)
    assert len(times) == 5
    assert times == sorted(times)
    assert all(t > utcnow() for t in times)


def test_preview_of_a_broken_cron_is_empty():
    assert preview_occurrences("nonsense", 5) == []


def test_next_occurrence_advances_to_the_following_slot():
    base = to_utc(datetime(2026, 9, 22, 9, 0, 0))
    nxt = next_occurrence("0 9,12,15,18 * * *", after=base)
    assert to_local(nxt).hour == 12


def test_a_late_run_resumes_rather_than_backfilling():
    """Firing at 10:30 for the 09:00 slot must go to 12:00, not back to 09:00."""
    base = to_utc(datetime(2026, 9, 22, 10, 30, 0))
    nxt = next_occurrence("0 9,12,15,18 * * *", after=base)
    assert to_local(nxt).hour == 12


def test_last_slot_of_the_day_rolls_over():
    base = to_utc(datetime(2026, 9, 22, 18, 0, 0))
    nxt = next_occurrence("0 9,12,15,18 * * *", after=base)
    local = to_local(nxt)
    assert local.hour == 9
    assert local.day == 23


@pytest.mark.parametrize(
    "start",
    [
        "2026-10-30",  # before the US fall-back
        "2026-10-31",  # the day it crosses
        "2026-11-01",  # after
        "2026-03-07",  # the day it crosses spring-forward
        "2026-03-08",
    ],
)
def test_nine_am_stays_nine_am_across_dst(start):
    """Regression: croniter given an aware datetime does absolute-duration
    arithmetic, so a daily 9am schedule drifted to 10am over the fall-back."""
    base = to_utc(datetime.strptime(f"{start} 09:00:00", "%Y-%m-%d %H:%M:%S"))
    nxt = next_occurrence("0 9 * * *", after=base)
    local = to_local(nxt)
    assert (local.hour, local.minute) == (9, 0)


#: 01:12 local the second time round on the US fall-back night (06:12 UTC):
#: every wall-clock time later in that hour already happened, an hour ago.
REPEATED_HOUR = datetime(2026, 11, 1, 6, 12)


@pytest.mark.parametrize(
    "expression",
    ["@slots 01:30,09:00", "@every sun at 01:30,09:00", "*/15 * * * *", "30 1,9 * * *"],
)
def test_the_next_run_is_never_in_the_past_in_the_repeated_hour(expression):
    """Regression: the wall clock said 01:30 was still ahead, but its UTC was
    the first 01:30 -- an hour gone. register() fires a past time at once, and
    that fire computed the same past time again: a repost loop until 02:00."""
    nxt = next_occurrence(expression, after=REPEATED_HOUR)
    assert nxt is not None
    assert nxt > REPEATED_HOUR


def test_a_slot_in_the_repeated_hour_is_not_fired_twice():
    # 01:30 already fired at 05:30 UTC; the next run is 09:00, not 01:30 again.
    nxt = next_occurrence("@slots 01:30,09:00", after=REPEATED_HOUR)
    assert to_local(nxt).hour == 9


def test_preview_steps_forward_across_the_repeated_hour(monkeypatch):
    from hub.posting.services import recurrence

    monkeypatch.setattr(recurrence, "utcnow", lambda: datetime(2026, 11, 1, 4, 0))
    runs = preview_occurrences("*/30 * * * *", 6)
    assert runs == sorted(set(runs)), "repeated or out-of-order runs"


# --- only one process may reclaim ---


async def test_the_lock_is_held_by_one_scheduler_at_a_time(session, scheduler):
    """reclaim_abandoned is only safe while this is the only scheduler."""
    other = SchedulerService()
    try:
        assert await scheduler._acquire_lock() is True
        assert await other._acquire_lock() is False, "two processes both reclaiming"
    finally:
        await scheduler._release_lock()
        await other._release_lock()


async def test_releasing_hands_the_lock_on(session, scheduler):
    other = SchedulerService()
    try:
        assert await scheduler._acquire_lock() is True
        await scheduler._release_lock()
        assert await other._acquire_lock() is True, "the lock was never released"
    finally:
        await other._release_lock()


async def test_a_process_without_the_lock_does_not_reclaim(session, scheduler):
    """The bug this guards.

    uvicorn runs the whole lifespan before binding its socket, so a second
    instance that cannot even start -- port already taken -- still reached
    reclaim_abandoned and handed a mid-send post back to 'pending'.
    """
    post = await make_post(session, when=utcnow() - timedelta(minutes=1))
    post.status = "processing"
    await session.commit()

    holder = SchedulerService()
    try:
        assert await holder._acquire_lock() is True

        # The second process: start() only reclaims behind the lock.
        assert await scheduler._acquire_lock() is False

        await session.rollback()
        await session.refresh(post)
        assert post.status == "processing", "a mid-send post was handed back"
    finally:
        await holder._release_lock()
        await scheduler._release_lock()


def test_the_lock_name_is_scoped_to_the_database(monkeypatch):
    """The lock's name says which database's scheduler holds it."""
    from hub.posting.services import scheduler_service as module

    monkeypatch.setattr(
        module.settings, "database_url", "postgresql+asyncpg://u:p@h:5432/prod_db"
    )
    assert module.scheduler_lock_name() == "smp-scheduler:prod_db"

    monkeypatch.setattr(
        module.settings, "database_url", "postgresql+asyncpg://u:p@h:5432/staging_db"
    )
    assert module.scheduler_lock_name() == "smp-scheduler:staging_db"
    assert len(module.scheduler_lock_name()) <= 64


async def test_the_lock_connection_is_not_left_to_time_out(session, scheduler):
    """The connection holding the lock is never closed for sitting idle.

    The lock lives and dies with its connection, and that connection then sits
    idle for as long as the process runs. If the server closed idle sessions,
    the lock would go with nothing to say so, and a second scheduler could take
    it and reclaim posts the first one is mid-send.
    """
    try:
        assert await scheduler._acquire_lock() is True
        held = (
            await scheduler._lock_conn.execute(text("SHOW idle_session_timeout"))
        ).scalar_one()
        assert held == "0"
        state = (
            await session.execute(
                text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": await _lock_pid(scheduler)},
            )
        ).scalar_one()
        assert state == "idle", "the lock connection was left inside a transaction"
    finally:
        await scheduler._release_lock()


async def _lock_pid(scheduler) -> int:
    pid = (await scheduler._lock_conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    await scheduler._lock_conn.commit()
    return pid


async def test_a_lock_lost_under_us_is_noticed(session, scheduler):
    """A kept connection is not a guarantee, so the hold is re-checked.

    A database restart, a dropped connection or an admin's pg_terminate_backend
    all release the lock, with no notification. Believing it still holds a lock
    it lost is worse than never taking one: the reclaim guard switches itself
    off silently.
    """
    other = SchedulerService()
    try:
        assert await scheduler._acquire_lock() is True
        assert await scheduler._verify_lock() is True

        pid = await _lock_pid(scheduler)
        await session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        await session.commit()

        assert await scheduler._verify_lock() is False, "lost the lock without noticing"
        assert scheduler._lock_conn is None, "a dead connection was kept"
        assert await other._acquire_lock() is True, "the lock was never really released"
    finally:
        await scheduler._release_lock()
        await other._release_lock()


async def test_the_refill_retakes_a_lock_it_lost(session, scheduler):
    """Losing the lock is not permanent; the daily refill takes it back.

    Otherwise one dropped connection means no reclaim for the life of the
    process, and the next post left mid-send by a restart stays stranded.
    """
    try:
        assert await scheduler._acquire_lock() is True
        pid = await _lock_pid(scheduler)
        await session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        await session.commit()
        assert await scheduler._verify_lock() is False

        await scheduler._refill_job()

        assert scheduler._lock_conn is not None, "the refill did not retake the lock"
        assert await scheduler._verify_lock() is True
    finally:
        await scheduler._release_lock()


async def test_a_token_refresh_failure_cannot_break_the_daily_refill(
    session, scheduler, monkeypatch
):
    """Renewing tokens rides on the refill. If it raised through, one bad
    platform response would stop the day's posts being scheduled."""
    from hub.posting.services import token_refresh

    async def explode(**_):
        raise RuntimeError("Meta is down")

    monkeypatch.setattr(token_refresh, "refresh_due_tokens", explode)
    post = await make_post(session, when=utcnow() + timedelta(hours=1))

    try:
        await scheduler._refill_job()  # must not raise
        assert scheduler.is_registered(post.id)
    finally:
        # The refill takes the advisory lock on a connection of its own; left
        # held, it is found by the garbage collector in some later test.
        await scheduler._release_lock()
