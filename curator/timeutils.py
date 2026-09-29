"""UTC <-> display time. Stored datetimes are naive UTC, as in the posting app."""

from __future__ import annotations

from datetime import UTC, datetime

from curator.config import get_settings


def utcnow() -> datetime:
    """Current UTC time, naive -- matching how it is stored."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_naive_utc(dt: datetime | None) -> datetime | None:
    """Any datetime -> naive UTC. A naive input is assumed to be UTC already."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def format_local(dt: datetime | None) -> str:
    """Human-readable local time, for templates.

    Built by hand rather than with ``%-I``: that flag is glibc-only, and this
    runs on Windows, where strftime raises ValueError on it.
    """
    if dt is None:
        return "—"
    local = dt.replace(tzinfo=UTC).astimezone(get_settings().tz)
    hour = local.hour % 12 or 12
    return f"{local:%b} {local.day}, {hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"
