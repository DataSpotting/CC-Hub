"""The curator's time helpers: ``hub.core.timeutils`` bound to ``APP_TIMEZONE`` from its
settings. Stored datetimes are naive UTC. Each takes ``tz`` to pin another zone (the tests do)."""

from __future__ import annotations

from datetime import datetime

from hub.core import timeutils as core
from hub.core.timeutils import QUICK_PICKS, to_naive_utc, utcnow
from hub.curator.config import get_settings

__all__ = ["QUICK_PICKS", "format_local", "format_local_input", "local_to_utc", "parse_local_input",
           "quick_pick", "to_naive_utc", "utcnow"]


def format_local(dt: datetime | None) -> str:
    """Human-readable local time, for templates: "Dec 6, 9:30 AM"."""
    return core.short_local(dt, get_settings().tz)


def local_to_utc(local: datetime, tz=None) -> datetime:
    """A naive wall-clock time in the operator's zone -> naive UTC."""
    return core.to_utc(local, tz or get_settings().tz)


def parse_local_input(raw: str | None, tz=None) -> datetime | None:
    """A ``datetime-local`` form value ("2026-10-02T08:30") -> naive UTC, to the minute."""
    return core.parse_local_input(raw, tz or get_settings().tz, keep_seconds=False)


def format_local_input(dt: datetime | None, tz=None) -> str:
    """Naive UTC -> a ``datetime-local`` value in the operator's zone."""
    return core.format_local_input(dt, tz or get_settings().tz)


def quick_pick(name: str, now: datetime | None = None, tz=None) -> datetime | None:
    """One of QUICK_PICKS as naive UTC, worked out in the operator's zone."""
    return core.quick_pick(name, tz or get_settings().tz, now)
