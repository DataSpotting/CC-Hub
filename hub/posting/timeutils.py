"""UTC <-> display-timezone conversion.

The database stores naive datetimes that are always UTC. The UI shows and
accepts local times in ``APP_TIMEZONE``. Every crossing of that boundary goes
through this module, so there is exactly one place to get it wrong.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.config import settings


def utcnow() -> datetime:
    """Current UTC time, naive -- matching how it is stored."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def aware_utcnow() -> datetime:
    """Current UTC time, timezone-aware. For APScheduler, which wants aware."""
    return datetime.now(timezone.utc)


def to_local(dt: datetime | None) -> datetime | None:
    """Naive UTC (as stored) -> aware local time for display."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(settings.tz)


def to_utc(dt: datetime | None) -> datetime | None:
    """Local time (naive, as typed in the UI) -> naive UTC for storage."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=settings.tz)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def to_aware_utc(dt: datetime | None) -> datetime | None:
    """Naive UTC (as stored) -> aware UTC. For APScheduler triggers."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_local(dt: datetime | None, fmt: str = "%b %d, %Y %-I:%M %p") -> str:
    """Human-readable local time. Used as a Jinja filter."""
    local = to_local(dt)
    if local is None:
        return "—"
    return local.strftime(fmt)


def format_local_input(dt: datetime | None) -> str:
    """Local time formatted for an <input type="datetime-local"> value."""
    local = to_local(dt)
    if local is None:
        return ""
    return local.strftime("%Y-%m-%dT%H:%M")


def parse_local_input(value: str | None) -> datetime | None:
    """Parse an <input type="datetime-local"> value into naive UTC."""
    if not value:
        return None
    text = value.strip().replace(" ", "T")
    # Browsers send either "YYYY-MM-DDTHH:MM" or "...:SS".
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return to_utc(datetime.strptime(text, fmt))
        except ValueError:
            continue
    raise ValueError(f"Could not parse {value!r} as a local date and time")


def humanize_delta(dt: datetime | None, *, now: datetime | None = None) -> str:
    """Relative time, e.g. 'in 3h 20m' or '5m ago'."""
    if dt is None:
        return "—"
    reference = now or utcnow()
    seconds = int((dt - reference).total_seconds())
    future = seconds >= 0
    seconds = abs(seconds)

    if seconds < 60:
        text = f"{seconds}s"
    elif seconds < 3600:
        text = f"{seconds // 60}m"
    elif seconds < 86400:
        hours, minutes = divmod(seconds // 60, 60)
        text = f"{hours}h {minutes}m" if minutes else f"{hours}h"
    else:
        days = seconds // 86400
        hours = (seconds % 86400) // 3600
        text = f"{days}d {hours}h" if hours else f"{days}d"

    return f"in {text}" if future else f"{text} ago"
