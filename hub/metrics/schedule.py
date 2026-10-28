"""When the daily pull runs. Pure functions, so the clock-change cases are testable."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def next_run(after: datetime, at: time, tz: ZoneInfo) -> datetime:
    """The next time local wall-clock ``at`` occurs, strictly after ``after``.

    Both are naive UTC, like every datetime stored here. The day is walked on
    the local calendar and each candidate converted on its own, so a run stays
    at 05:00 local across a clock change instead of drifting to 04:00 or 06:00
    (24 hours later in UTC would). A time that does not exist that day (the
    spring-forward gap) is taken as the wall time zoneinfo resolves it to.
    """
    local_day = after.replace(tzinfo=UTC).astimezone(tz).date()
    for offset in range(0, 3):
        candidate = _utc(local_day + timedelta(days=offset), at, tz)
        if candidate > after:
            return candidate
    raise AssertionError("unreachable: one of the next three local days is later")


def _utc(day: date, at: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, at, tzinfo=tz).astimezone(UTC).replace(tzinfo=None)


def is_due(last_ok: datetime | None, now: datetime, at: time, tz: ZoneInfo) -> bool:
    """Whether today's pull (the latest scheduled time that has passed) is missing.

    Lets a restart catch up: a container that was down at 05:00 pulls when it
    comes back, and one that already pulled this morning does not pull again.
    """
    previous = next_run(now - timedelta(days=2), at, tz)
    while (following := next_run(previous, at, tz)) <= now:
        previous = following
    return last_ok is None or last_ok < previous
