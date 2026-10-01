"""Keeps the live quote schedule in step with its configuration.

The runtime mechanism is unchanged: a recurring series is one pending
``scheduled_posts`` row that, when it fires, posts and inserts its successor.
This module owns the *managed* series -- the one the Automation page controls --
so turning the schedule on, off, or changing when it runs updates that row and
its scheduler job rather than leaving the operator to hand-edit a post.

The managed series is marked with ``options.automation = True``. That flag is
what separates it from recurring posts created by hand on the Compose page,
which this module must never touch.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import SessionLocal
from app.models import ScheduledPost
from services.image_service import normalise_card_style
from services.recurrence import next_occurrence
from services.scheduler_service import scheduler_service
from services.settings_service import QuoteAutomation, get_quote_automation

logger = logging.getLogger(__name__)

AUTOMATION_FLAG = "automation"


def _options_for(config: QuoteAutomation) -> dict:
    options: dict = {AUTOMATION_FLAG: True, "image_preset": config.image_preset}
    if config.content_type == "quote_image":
        options["card_style"] = normalise_card_style(config.card_style)
    if config.author_id is not None:
        options["author_id"] = config.author_id
    return options


async def find_managed_series(session: AsyncSession) -> ScheduledPost | None:
    """The pending head of the managed series, if the schedule is running.

    Only one should ever exist. If an older head somehow survives -- a crash
    between insert and cancel -- the newest wins and the rest are cleaned up by
    ``_cancel_extra_heads``.
    """
    rows = (
        (
            await session.execute(
                select(ScheduledPost)
                .where(
                    ScheduledPost.status == "pending",
                    ScheduledPost.source == "recurring_quote",
                    ScheduledPost.recurrence.is_not(None),
                )
                .order_by(ScheduledPost.id.desc())
            )
        )
        .scalars()
        .all()
    )

    managed = [row for row in rows if (row.options or {}).get(AUTOMATION_FLAG)]
    if not managed:
        return None

    if len(managed) > 1:
        await _cancel_extra_heads(session, managed[1:])

    return managed[0]


async def _cancel_extra_heads(
    session: AsyncSession, extras: list[ScheduledPost]
) -> None:
    for row in extras:
        logger.warning("Cancelling duplicate managed series head %s", row.id)
        row.status = "cancelled"
        row.recurrence = None
        scheduler_service.unregister(row.id)
    await session.commit()


async def apply(session: AsyncSession, config: QuoteAutomation) -> ScheduledPost | None:
    """Make the live schedule match the configuration.

    Returns the pending head when the schedule is on, or None when it is off.
    Safe to call repeatedly: it updates the existing head rather than stacking
    up new ones.
    """
    existing = await find_managed_series(session)

    if not config.enabled:
        if existing is not None:
            await stop(session)
        return None

    next_time = next_occurrence(config.recurrence)
    if next_time is None:
        logger.error(
            "Could not work out a next run from %r; schedule not started.",
            config.recurrence,
        )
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
        )
        session.add(head)
        await session.commit()
        await session.refresh(head)
        logger.info("Quote schedule started as post %s at %s", head.id, next_time)
    else:
        head = existing
        head.content_type = config.content_type
        head.platforms = config.platforms
        head.options = _options_for(config)
        head.cooldown_days = config.cooldown_days
        head.max_retries = config.max_retries

        # Only move the next run when the schedule itself changed. Re-saving
        # unrelated settings should not push the next post back.
        if head.recurrence != config.recurrence:
            head.recurrence = config.recurrence
            head.scheduled_time = next_time
            logger.info(
                "Quote schedule changed to %r; post %s moves to %s",
                config.recurrence,
                head.id,
                next_time,
            )

        await session.commit()
        await session.refresh(head)

    scheduler_service.register(head.id, head.scheduled_time)
    return head


async def reconcile() -> ScheduledPost | None:
    """Bring the live schedule back in line with the saved configuration.

    ``apply`` is otherwise only reached by submitting the form, so nothing
    repairs a series that ended while the configuration still says it is on --
    and the page would show "Off" while ``app_settings`` says enabled, with no
    way back except re-saving. Cancelling the head from the dashboard is one
    way to land there.

    Opens its own session: the lifespan has no request to borrow one from.
    """
    async with SessionLocal() as session:
        config = await get_quote_automation(session)
        existing = await find_managed_series(session)
        head = await apply(session, config)

        if config.enabled and existing is None and head is not None:
            logger.warning(
                "Quote schedule was enabled but had no live series; "
                "restarted it, next post at %s",
                head.scheduled_time,
            )

        return head


async def stop(session: AsyncSession) -> None:
    """Turn the schedule off.

    Cancelling the pending head is enough to end the series: a successor is
    only created when a head fires, so nothing follows it.
    """
    head = await find_managed_series(session)
    if head is None:
        return

    head.status = "cancelled"
    head.recurrence = None
    await session.commit()
    scheduler_service.unregister(head.id)
    logger.info("Quote schedule stopped at post %s", head.id)
