"""UTC <-> the operator's local time, for every part of the hub.

The database stores naive datetimes that are always UTC; pages show and accept local times in
``APP_TIMEZONE``. Every crossing of that boundary goes through here. Each function takes the zone
as ``tz``: the parts' own ``timeutils`` modules pass their settings' zone (one ``APP_TIMEZONE``
in the hub's one ``.env``), so their tests can still pin a zone of their own. Posting's and the
curator's copies were merged here in phase 5; the two display formats stay, as each part's pages
show them.

Wall-clock rules (both parts relied on them): a local time is attached with ``fold=0``, so the
first of an hour that happens twice in the autumn is taken, and a time that never happens (the
spring-forward gap) comes out an hour later, as a wall clock would read it. "Tomorrow 8am" across
a clock change is 8am local, not 24 hours on.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo


def utcnow() -> datetime:
    """Current UTC time, naive -- matching how it is stored."""
    return datetime.now(UTC).replace(tzinfo=None)


def aware_utcnow() -> datetime:
    """Current UTC time, timezone-aware. For APScheduler, which wants aware."""
    return datetime.now(UTC)


def to_naive_utc(dt: datetime | None) -> datetime | None:
    """Any datetime -> naive UTC. A naive input is assumed to be UTC already."""
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def to_aware_utc(dt: datetime | None) -> datetime | None:
    """Naive UTC (as stored) -> aware UTC. For APScheduler triggers."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_local(dt: datetime | None, tz: tzinfo) -> datetime | None:
    """Naive UTC (as stored) -> aware local time for display."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz)


def to_utc(dt: datetime | None, tz: tzinfo) -> datetime | None:
    """Local wall-clock time (naive, as typed) -> naive UTC for storage. An aware time keeps
    its own zone."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC).replace(tzinfo=None)


def local_day_start(day: date, tz: tzinfo) -> datetime:
    """Midnight of a local day, as naive UTC."""
    return to_utc(datetime.combine(day, time()), tz)


def short_local(dt: datetime | None, tz: tzinfo) -> str:
    """"Dec 6, 9:30 AM": the curator's display format.

    Built by hand rather than with ``%-I``, a glibc-only flag that raises on Windows, where the
    standalone curator still runs.
    """
    local = to_local(dt, tz)
    if local is None:
        return "—"
    hour = local.hour % 12 or 12
    return f"{local:%b} {local.day}, {hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'}"


def format_local(dt: datetime | None, tz: tzinfo, fmt: str = "%b %d, %Y %-I:%M %p") -> str:
    """Local time through ``strftime``: posting's display format by default."""
    local = to_local(dt, tz)
    if local is None:
        return "—"
    return local.strftime(fmt)


def format_local_input(dt: datetime | None, tz: tzinfo) -> str:
    """Naive UTC -> an ``<input type="datetime-local">`` value in the operator's zone."""
    local = to_local(dt, tz)
    return local.strftime("%Y-%m-%dT%H:%M") if local else ""


def parse_local_input(value: str | None, tz: tzinfo, *, keep_seconds: bool = True) -> datetime | None:
    """An ``<input type="datetime-local">`` value -> naive UTC; None for blank.

    Browsers send "YYYY-MM-DDTHH:MM" or with ":SS"; a space for the "T" is taken too. Raises
    ValueError for something that is not a time. ``keep_seconds=False`` drops seconds (the
    curator's picks are to the minute).
    """
    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            local = datetime.strptime(text.replace(" ", "T"), fmt)
        except ValueError:
            continue
        if not keep_seconds:
            local = local.replace(second=0)
        return to_utc(local, tz)
    raise ValueError(f"Could not parse {value!r} as a local date and time")


#: The quick picks offered next to the date and time picker.
QUICK_PICKS: dict[str, str] = {
    "1h": "In 1 hour",
    "tonight": "Tonight 7pm",
    "tomorrow": "Tomorrow 8am",
}


def quick_pick(name: str, tz: tzinfo, now: datetime | None = None) -> datetime | None:
    """One of QUICK_PICKS as naive UTC, worked out in the operator's zone.

    "Tonight 7pm" after 7pm means tomorrow at 7pm: a pick that lands in the past would be
    refused, and the operator plainly meant the next one.
    """
    now = now or utcnow()
    local_now = now.replace(tzinfo=UTC).astimezone(tz).replace(tzinfo=None)
    if name == "1h":
        return (now + timedelta(hours=1)).replace(second=0, microsecond=0)
    if name == "tonight":
        target = local_now.replace(hour=19, minute=0, second=0, microsecond=0)
        if target <= local_now:
            target += timedelta(days=1)
        return to_utc(target, tz)
    if name == "tomorrow":
        target = (local_now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
        return to_utc(target, tz)
    return None


def humanize_delta(dt: datetime | None, *, now: datetime | None = None) -> str:
    """Relative time, e.g. 'in 3h 20m' or '5m ago'."""
    if dt is None:
        return "—"
    seconds = int((dt - (now or utcnow())).total_seconds())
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
        days, hours = seconds // 86400, (seconds % 86400) // 3600
        text = f"{days}d {hours}h" if hours else f"{days}d"
    return f"in {text}" if future else f"{text} ago"
