"""Scheduler: job lifecycle, claiming, misfire handling and cron semantics."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import ScheduledPost
from app.timeutils import to_aware_utc, to_local, to_utc, utcnow
from services.recurrence import (
    is_valid_recurrence,
    next_occurrence,
    preview_occurrences,
)
from services.scheduler_service import SchedulerService, job_id_for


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


async def test_an_overdue_recurring_head_continues_the_series(session, scheduler):
    """The bug this guards against: a series only advances when one of its rows
    fires, so skipping the head used to end it for good. Two hours of downtime
    silently stopped a daily schedule forever."""
    head = await make_post(
        session,
        recurrence="@slots 09:00,18:00",
        when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3),
    )

    counts = await scheduler.rehydrate()

    await session.rollback()
    await session.refresh(head)
    assert head.status == "skipped"
    assert counts["revived"] == 1

    successor = (
        (
            await session.execute(
                select(ScheduledPost).where(
                    ScheduledPost.status == "pending",
                    ScheduledPost.id != head.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(successor) == 1
    assert successor[0].recurrence == "@slots 09:00,18:00"
    assert successor[0].scheduled_time > utcnow()


async def test_the_revived_successor_keeps_its_job(session, scheduler):
    """The successor is not in the row set rehydrate iterated, so the stale-job
    sweep at the end would otherwise cancel the job just registered for it."""
    head = await make_post(
        session,
        recurrence="@slots 09:00",
        when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3),
    )
    # Read before the rollback: it expires `head`, and touching an expired
    # attribute afterwards is a lazy reload, which cannot run from here.
    head_id = head.id

    await scheduler.rehydrate()
    await session.rollback()

    successor = (
        (
            await session.execute(
                select(ScheduledPost).where(
                    ScheduledPost.status == "pending",
                    ScheduledPost.id != head_id,
                )
            )
        )
        .scalars()
        .one()
    )
    assert scheduler.is_registered(successor.id)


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
    assert counts["revived"] == 0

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


async def test_an_overdue_one_off_still_just_skips(session, scheduler):
    """Only a series is revived; a one-off missed post stays missed."""
    post = await make_post(
        session, when=utcnow() - timedelta(hours=settings.misfire_grace_hours + 3)
    )

    counts = await scheduler.rehydrate()

    await session.rollback()
    assert counts["skipped"] == 1
    assert counts["revived"] == 0

    rows = (await session.execute(select(ScheduledPost))).scalars().all()
    assert [r.id for r in rows] == [post.id]


async def test_rehydrate_drops_jobs_whose_post_is_no_longer_pending(session, scheduler):
    post = await make_post(session, when=utcnow() + timedelta(hours=1))
    scheduler.register(post.id, post.scheduled_time)

    post.status = "cancelled"
    await session.commit()

    await scheduler.rehydrate()
    assert not scheduler.is_registered(post.id)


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
