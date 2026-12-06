"""UTC <-> display time. Stored datetimes are naive UTC, as in the posting app."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.curator.config import get_settings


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


#: The quick picks offered next to the date and time picker.
QUICK_PICKS: dict[str, str] = {
    "1h": "In 1 hour",
    "tonight": "Tonight 7pm",
    "tomorrow": "Tomorrow 8am",
}


def local_to_utc(local: datetime, tz=None) -> datetime:
    """A naive wall-clock time in the operator's zone -> naive UTC.

    ``fold=0`` picks the first of an hour that happens twice in the autumn,
    and a time that never happens (the spring-forward gap) comes out an hour
    later, which is how a wall clock would read it.
    """
    zone = tz or get_settings().tz
    return local.replace(tzinfo=zone).astimezone(UTC).replace(tzinfo=None)


def parse_local_input(raw: str | None, tz=None) -> datetime | None:
    """A ``datetime-local`` form value ("2026-10-02T08:30") -> naive UTC.

    None for blank. Raises ValueError for something that is not a time.
    """
    text = (raw or "").strip()
    if not text:
        return None
    return local_to_utc(datetime.fromisoformat(text).replace(second=0, microsecond=0), tz)


def format_local_input(dt: datetime | None, tz=None) -> str:
    """Naive UTC -> a ``datetime-local`` value in the operator's zone."""
    if dt is None:
        return ""
    zone = tz or get_settings().tz
    return dt.replace(tzinfo=UTC).astimezone(zone).strftime("%Y-%m-%dT%H:%M")


def quick_pick(name: str, now: datetime | None = None, tz=None) -> datetime | None:
    """One of QUICK_PICKS as naive UTC, worked out in the operator's zone.

    "Tonight 7pm" after 7pm means tomorrow at 7pm: a pick that lands in the
    past would be refused, and the operator plainly meant the next one.
    """
    zone = tz or get_settings().tz
    now = now or utcnow()
    local_now = now.replace(tzinfo=UTC).astimezone(zone).replace(tzinfo=None)
    if name == "1h":
        return (now + timedelta(hours=1)).replace(second=0, microsecond=0)
    if name == "tonight":
        target = local_now.replace(hour=19, minute=0, second=0, microsecond=0)
        if target <= local_now:
            target += timedelta(days=1)
        return local_to_utc(target, zone)
    if name == "tomorrow":
        target = (local_now + timedelta(days=1)).replace(hour=8, minute=0, second=0,
                                                         microsecond=0)
        return local_to_utc(target, zone)
    return None
