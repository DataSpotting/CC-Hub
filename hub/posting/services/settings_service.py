"""Operator-editable configuration.

Before this existed, the quote schedule lived only as a cron string typed into
the Compose form, and the cooldown was the literal 180 repeated in six places.
Both now come from here, so changing them is a form submission rather than a
code edit and a restart.

Deployment facts (database URL, secrets, timezone) stay in ``app.config``.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppSetting
from services.scheduler_service import format_slots, parse_slots

logger = logging.getLogger(__name__)

QUOTE_AUTOMATION_KEY = "quote_automation"

#: The spec's worked example: four quotes a day.
DEFAULT_SLOTS = ["09:00", "12:00", "15:00", "18:00"]
DEFAULT_COOLDOWN_DAYS = 180
MAX_SLOTS = 24


@dataclass
class QuoteAutomation:
    """Configuration for the recurring quote poster."""

    enabled: bool = False
    slots: list[str] = field(default_factory=lambda: list(DEFAULT_SLOTS))
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS
    content_type: str = "quote_image"
    image_preset: str = "square"
    #: {"bluesky": {}, "reddit": {"subreddit": "quotes"}}
    platforms: dict[str, dict] = field(default_factory=dict)
    #: None means draw from every author.
    author_id: int | None = None
    max_retries: int = 3

    @property
    def recurrence(self) -> str:
        """The recurrence string the scheduler understands."""
        return format_slots(self.slots)

    def validate(self) -> list[str]:
        """Problems with this configuration, as messages for the operator."""
        problems: list[str] = []

        if not self.slots:
            problems.append("Add at least one time slot.")
        elif len(self.slots) > MAX_SLOTS:
            problems.append(f"That is more than {MAX_SLOTS} slots in a day.")
        elif parse_slots(self.recurrence) is None:
            problems.append("One of the time slots is not a valid time.")

        if self.cooldown_days < 0:
            problems.append("Cooldown cannot be negative.")
        if self.cooldown_days > 3650:
            problems.append("Cooldown cannot be more than 10 years.")

        if self.content_type not in ("quote", "quote_image"):
            problems.append("Post type must be a text quote or a quote card.")

        if self.image_preset not in ("square", "portrait", "landscape"):
            problems.append("Unknown card shape.")

        if self.enabled and not self.platforms:
            problems.append("Choose at least one platform before turning this on.")

        for name, options in self.platforms.items():
            if name == "reddit" and not (options or {}).get("subreddit"):
                problems.append("Reddit needs a subreddit to post quotes to.")

        return problems


def normalise_slots(raw: list[str]) -> list[str]:
    """Clean up submitted slots: valid, zero-padded, deduplicated, sorted.

    Sorting matters beyond tidiness -- the scheduler walks slots in order to
    find the next one, and the UI should show them the way they will fire.
    """
    seen: set[tuple[int, int]] = set()

    for value in raw:
        text = (value or "").strip()
        if not text:
            continue
        try:
            hour_text, minute_text = text.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except ValueError:
            logger.warning("Ignoring unparseable time slot %r", text)
            continue
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            seen.add((hour, minute))
        else:
            logger.warning("Ignoring out-of-range time slot %r", text)

    return [f"{hour:02d}:{minute:02d}" for hour, minute in sorted(seen)]


async def _read(session: AsyncSession, key: str) -> dict[str, Any] | None:
    row = (
        await session.execute(select(AppSetting).where(AppSetting.key == key))
    ).scalar_one_or_none()
    return row.value if row else None


async def _write(session: AsyncSession, key: str, value: dict[str, Any]) -> None:
    row = (
        await session.execute(select(AppSetting).where(AppSetting.key == key))
    ).scalar_one_or_none()

    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value

    await session.commit()


async def get_quote_automation(session: AsyncSession) -> QuoteAutomation:
    """Current configuration, falling back to defaults.

    Unknown keys in a stored blob are ignored rather than raising, so adding a
    field later does not break a database written by an older version.
    """
    stored = await _read(session, QUOTE_AUTOMATION_KEY)
    if not stored:
        return QuoteAutomation()

    allowed = set(QuoteAutomation.__dataclass_fields__)
    filtered = {k: v for k, v in stored.items() if k in allowed}

    config = QuoteAutomation(**filtered)
    config.slots = normalise_slots(config.slots)
    return config


async def save_quote_automation(
    session: AsyncSession, config: QuoteAutomation
) -> None:
    await _write(session, QUOTE_AUTOMATION_KEY, asdict(config))
    logger.info(
        "Quote automation saved: enabled=%s slots=%s cooldown=%s platforms=%s",
        config.enabled,
        config.slots,
        config.cooldown_days,
        list(config.platforms),
    )


async def default_cooldown_days(session: AsyncSession) -> int:
    """The configured cooldown, for pages that need a sensible default."""
    return (await get_quote_automation(session)).cooldown_days
