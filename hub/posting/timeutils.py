"""Posting's time helpers: ``hub.core.timeutils`` bound to ``APP_TIMEZONE`` from its settings.

The database stores naive datetimes that are always UTC; the UI shows and accepts local times.
Every crossing of that boundary goes through here, and the arithmetic lives once, in the core
module the curator uses too.
"""

from __future__ import annotations

from datetime import date, datetime

from hub.core import timeutils as core
from hub.core.timeutils import aware_utcnow, humanize_delta, to_aware_utc, utcnow
from hub.posting.config import settings

__all__ = ["aware_utcnow", "format_local", "format_local_input", "humanize_delta", "local_day_start",
           "parse_local_input", "to_aware_utc", "to_local", "to_utc", "utcnow"]


def to_local(dt: datetime | None) -> datetime | None:
    """Naive UTC (as stored) -> aware local time for display."""
    return core.to_local(dt, settings.tz)


def to_utc(dt: datetime | None) -> datetime | None:
    """Local time (naive, as typed in the UI) -> naive UTC for storage."""
    return core.to_utc(dt, settings.tz)


def local_day_start(day: date) -> datetime:
    """Midnight of a local day, as naive UTC."""
    return core.local_day_start(day, settings.tz)


def format_local(dt: datetime | None, fmt: str = "%b %d, %Y %-I:%M %p") -> str:
    """Human-readable local time. Used as a Jinja filter."""
    return core.format_local(dt, settings.tz, fmt)


def format_local_input(dt: datetime | None) -> str:
    """Local time formatted for an <input type="datetime-local"> value."""
    return core.format_local_input(dt, settings.tz)


def parse_local_input(value: str | None) -> datetime | None:
    """Parse an <input type="datetime-local"> value into naive UTC."""
    return core.parse_local_input(value, settings.tz)
