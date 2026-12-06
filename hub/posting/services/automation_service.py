"""Keeps each live quote schedule in step with its configuration.

The runtime mechanism is unchanged from when there was one schedule: a
recurring series is one pending ``scheduled_posts`` row that, when it fires,
posts and inserts its successor. Each ``quote_schedules`` row owns at most one
such series, found by ``scheduled_posts.schedule_id``. Turning a schedule on,
off, or changing when it runs updates that row and its scheduler job.

A series row also carries ``options.automation = True``. That flag is what the
rest of the app reads to treat a post as "owned by the Automation page" (no
dragging on the calendar, no editing on the Scheduled page); hand-made
recurring posts from Compose have neither and are never touched here.

How long a schedule runs is decided here too: ``next_run`` never returns a time
outside its window, and ``continue_series`` -- called by the scheduler each time
a series row fires -- counts the post and turns the schedule off once it has
reached its end, saying why on the schedule itself.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.database import SessionLocal
from hub.posting.models import QuoteSchedule, ScheduledPost
from hub.posting.services.image_service import normalise_card_style
from hub.posting.services.recurrence import next_occurrence
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.services.settings_service import (
    QuoteAutomation,
    automation_from_dict,
    automation_to_dict,
)
from hub.posting.timeutils import local_day_start, to_local, utcnow

logger = logging.getLogger(__name__)

AUTOMATION_FLAG = "automation"
MAX_NAME = 80
#: Enough for a schedule per kind of post and platform, with room to spare.
MAX_SCHEDULES = 30


def config_of(schedule: QuoteSchedule) -> QuoteAutomation:
    """The schedule's configuration; the row's ``enabled`` is the authority."""
    config = automation_from_dict(schedule.config)
    config.enabled = bool(schedule.enabled)
    return config


def clean_name(raw: str | None, fallback: str = "Quote schedule") -> str:
    text = " ".join(str(raw or "").split())
    return text[:MAX_NAME] or fallback


def _options_for(config: QuoteAutomation) -> dict:
    options: dict = {AUTOMATION_FLAG: True, "image_preset": config.image_preset}
    if config.content_type == "quote_image":
        options["card_style"] = normalise_card_style(config.card_style)
    if config.author_ids:
        options["author_ids"] = list(config.author_ids)
    if config.author_fields:
        options["author_fields"] = list(config.author_fields)
    options["rotation"] = config.rotation
    return options


async def list_schedules(session: AsyncSession) -> list[QuoteSchedule]:
    return list(
        (await session.execute(select(QuoteSchedule).order_by(QuoteSchedule.id))).scalars()
    )


# --- When a schedule may post ------------------------------------------------


def window(schedule: QuoteSchedule, config: QuoteAutomation) -> tuple[datetime | None, datetime | None]:
    """The span, in UTC, that the schedule posts in: (from, until).

    "from" is its start date's local midnight, if it has one. "until" is
    exclusive: the local midnight after an end date, or the start plus the
    weeks -- counted from when it was turned on, or from its start date if
    that is later.
    """
    starts = config.starts_on_date
    begin = local_day_start(starts) if starts else None
    end = None
    if config.end_kind == "date" and config.end_date_value is not None:
        end = local_day_start(config.end_date_value + timedelta(days=1))
    elif config.end_kind == "weeks":
        counted_from = max(t for t in (schedule.started_at or utcnow(), begin) if t is not None)
        end = counted_from + timedelta(weeks=config.end_weeks)
    return begin, end


def next_run(
    schedule: QuoteSchedule, config: QuoteAutomation, *, after: datetime | None = None
) -> datetime | None:
    """The next time this schedule posts, or None if it has nothing left."""
    if not config.recurrence:
        return None
    if config.end_kind == "posts" and schedule.posts_sent >= config.end_posts:
        return None
    begin, end = window(schedule, config)
    cursor = after or utcnow()
    if begin is not None and cursor < begin:
        # Just before midnight, so a slot at exactly 00:00 on the start day counts.
        cursor = begin - timedelta(seconds=1)
    when = next_occurrence(config.recurrence, after=cursor)
    if when is None or (end is not None and when >= end):
        return None
    return when


def end_reason(schedule: QuoteSchedule, config: QuoteAutomation) -> str:
    """Why a schedule with nothing left has finished, for the page."""
    if config.end_kind == "posts":
        return f"Finished after {schedule.posts_sent} post{'' if schedule.posts_sent == 1 else 's'}."
    if config.end_kind == "weeks":
        return f"Finished: it ran for its {config.end_weeks} week{'' if config.end_weeks == 1 else 's'}."
    if config.end_kind == "date" and config.end_date_value:
        return f"Finished: its end date, {config.end_date_value:%b %d, %Y}, has passed."
    return "Stopped: the schedule has no further run."


def describe_window(schedule: QuoteSchedule, config: QuoteAutomation) -> str:
    """"from Oct 6 until Dec 1", "for 4 weeks (ends Nov 3)", "after 30 posts (12 sent)"."""
    parts = []
    if config.starts_on_date and config.starts_on_date > to_local(utcnow()).date():
        parts.append(f"from {config.starts_on_date:%b %d}")
    _begin, end = window(schedule, config)
    if config.end_kind == "date" and config.end_date_value:
        parts.append(f"until {config.end_date_value:%b %d, %Y}")
    elif config.end_kind == "weeks":
        ends = f" (ends {to_local(end):%b %d})" if end and schedule.enabled else ""
        parts.append(f"for {config.end_weeks} week{'' if config.end_weeks == 1 else 's'}{ends}")
    elif config.end_kind == "posts":
        parts.append(f"for {config.end_posts} posts ({schedule.posts_sent} sent)")
    else:
        parts.append("with no end")
    return ", ".join(parts)


# --- The live series ---------------------------------------------------------


async def find_managed_series(session: AsyncSession, schedule_id: int) -> ScheduledPost | None:
    """The pending head of this schedule's series, if it is running.

    Only one should ever exist. If an older head somehow survives -- a crash
    between insert and cancel -- the newest wins and the rest are cancelled.
    """
    managed = list(
        (
            await session.execute(
                select(ScheduledPost)
                .where(
                    ScheduledPost.schedule_id == schedule_id,
                    ScheduledPost.status == "pending",
                    ScheduledPost.recurrence.is_not(None),
                )
                .order_by(ScheduledPost.id.desc())
            )
        ).scalars()
    )
    if not managed:
        return None
    if len(managed) > 1:
        await _cancel_extra_heads(session, managed[1:])
    return managed[0]


async def _cancel_extra_heads(session: AsyncSession, extras: list[ScheduledPost]) -> None:
    for row in extras:
        logger.warning("Cancelling duplicate managed series head %s", row.id)
        row.status = "cancelled"
        row.recurrence = None
        scheduler_service.unregister(row.id)
    await session.commit()


async def save(
    session: AsyncSession,
    config: QuoteAutomation,
    *,
    schedule: QuoteSchedule | None = None,
    name: str | None = None,
) -> QuoteSchedule:
    """Store a schedule's configuration (a new one when ``schedule`` is None).

    Turning it on from off starts its clock again: the post count, the weeks
    and any "finished" note belong to the run that just ended.
    """
    if schedule is None:
        schedule = QuoteSchedule(name=clean_name(name), enabled=False, config={})
        session.add(schedule)
    elif name is not None:
        schedule.name = clean_name(name, schedule.name)
    if config.enabled and not schedule.enabled:
        schedule.started_at = utcnow()
        schedule.posts_sent = 0
        schedule.ended_at = None
        schedule.end_note = None
    schedule.enabled = config.enabled
    schedule.config = automation_to_dict(config)
    await session.commit()
    await session.refresh(schedule)
    logger.info(
        "Schedule %s saved: enabled=%s recurrence=%r platforms=%s",
        schedule.id, schedule.enabled, config.recurrence, list(config.platforms),
    )
    return schedule


async def apply(session: AsyncSession, schedule: QuoteSchedule) -> ScheduledPost | None:
    """Make the schedule's live series match its configuration.

    Returns the pending head when it is on, or None when it is off -- or when
    it has nothing left to run, in which case it is turned off and says why.
    Safe to call repeatedly: it updates the existing head rather than stacking
    up new ones.
    """
    config = config_of(schedule)
    existing = await find_managed_series(session, schedule.id)

    if not config.enabled:
        if existing is not None:
            await stop(session, schedule)
        return None

    next_time = next_run(schedule, config)
    if next_time is None:
        if not config.recurrence:
            logger.error("Schedule %s has no usable recurrence; not started.", schedule.id)
            return None
        await finish(session, schedule, end_reason(schedule, config))
        return None

    if existing is None:
        head = ScheduledPost(
            source="recurring_quote",
            content_type=config.content_type,
            platforms=config.platforms,
            options=_options_for(config),
            scheduled_time=next_time,
            recurrence=config.recurrence,
            cooldown_days=config.cooldown_days,
            max_retries=config.max_retries,
            status="pending",
            schedule_id=schedule.id,
        )
        session.add(head)
        await session.commit()
        await session.refresh(head)
        logger.info("Schedule %s started as post %s at %s", schedule.id, head.id, next_time)
    else:
        head = existing
        head.content_type = config.content_type
        head.platforms = config.platforms
        head.options = _options_for(config)
        head.cooldown_days = config.cooldown_days
        head.max_retries = config.max_retries

        # Only move the next run when the schedule itself changed -- its times,
        # or its window, which can rule the current run out. Re-saving
        # unrelated settings should not push the next post back.
        begin, end = window(schedule, config)
        outside = (begin is not None and head.scheduled_time < begin) or (
            end is not None and head.scheduled_time >= end
        )
        if head.recurrence != config.recurrence or outside:
            head.recurrence = config.recurrence
            head.scheduled_time = next_time
            logger.info(
                "Schedule %s changed to %r; post %s moves to %s",
                schedule.id, config.recurrence, head.id, next_time,
            )
        await session.commit()
        await session.refresh(head)

    scheduler_service.register(head.id, head.scheduled_time)
    return head


async def stop(session: AsyncSession, schedule: QuoteSchedule) -> None:
    """End the live series. Cancelling the pending head is enough: a successor
    is only created when a head fires, so nothing follows it."""
    head = await find_managed_series(session, schedule.id)
    if head is None:
        return
    head.status = "cancelled"
    head.recurrence = None
    await session.commit()
    scheduler_service.unregister(head.id)
    logger.info("Schedule %s stopped at post %s", schedule.id, head.id)


async def turn_off(session: AsyncSession, schedule: QuoteSchedule) -> None:
    schedule.enabled = False
    config = config_of(schedule)
    schedule.config = automation_to_dict(config)
    await session.commit()
    await stop(session, schedule)


async def finish(session: AsyncSession, schedule: QuoteSchedule, note: str) -> None:
    """Turn a schedule off because it reached its end, and say so."""
    schedule.ended_at = utcnow()
    schedule.end_note = note[:255]
    await turn_off(session, schedule)
    logger.info("Schedule %s finished: %s", schedule.id, note)


async def continue_series(session: AsyncSession, post: ScheduledPost, *, sent: bool) -> datetime | None:
    """When the series row that just fired (or was skipped) should be followed.

    Called by the scheduler in place of a bare ``next_occurrence``. Counts a
    post that went out, and returns None -- turning the schedule off with a
    note -- once the schedule has reached its end.
    """
    schedule = await session.get(QuoteSchedule, post.schedule_id)
    if schedule is None or not schedule.enabled:
        # Deleted or turned off while this row was in flight.
        return None
    if sent:
        # In SQL, so a lost read-modify-write cannot undercount.
        await session.execute(
            update(QuoteSchedule)
            .where(QuoteSchedule.id == schedule.id)
            .values(posts_sent=QuoteSchedule.posts_sent + 1)
        )
        await session.commit()
        await session.refresh(schedule)
    config = config_of(schedule)
    when = next_run(schedule, config)
    if when is None:
        await finish(session, schedule, end_reason(schedule, config))
    return when


async def reconcile() -> list[ScheduledPost]:
    """Bring every live schedule back in line with its saved configuration.

    ``apply`` is otherwise only reached by saving, so nothing repairs a series
    that ended while its schedule still says it is on -- and the page would
    show it running with nothing scheduled. It also finishes a schedule whose
    end passed while the app was down.

    Opens its own session: the lifespan has no request to borrow one from.
    """
    heads: list[ScheduledPost] = []
    async with SessionLocal() as session:
        for schedule in await list_schedules(session):
            if not schedule.enabled:
                # Leftovers from a crash between turning off and cancelling.
                if await find_managed_series(session, schedule.id) is not None:
                    await stop(session, schedule)
                continue
            existing = await find_managed_series(session, schedule.id)
            head = await apply(session, schedule)
            if existing is None and head is not None:
                logger.warning(
                    "Schedule %s was on but had no live series; restarted it, next post at %s",
                    schedule.id, head.scheduled_time,
                )
            if head is not None:
                heads.append(head)
    return heads


async def delete(session: AsyncSession, schedule: QuoteSchedule) -> None:
    """Stop and delete a schedule. Its posts stay in history, unlinked."""
    await stop(session, schedule)
    await session.delete(schedule)
    await session.commit()


async def duplicate(session: AsyncSession, schedule: QuoteSchedule) -> QuoteSchedule:
    """A copy to start from, turned off so it cannot clash with the original."""
    config = config_of(schedule)
    config.enabled = False
    return await save(session, config, name=f"Copy of {schedule.name}"[:MAX_NAME])
