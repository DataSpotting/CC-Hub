"""The scoring window: the hours the schedule may ask Ollama for anything.

Ollama runs on the operator's PC, not beside the curator, so the PC only has to
be on for these hours (``SCORE_WINDOW``, in ``APP_TIMEZONE``). Inside them the
schedule checks every 30 minutes from the window's start and scores whatever is
waiting, as long as Ollama answers. Outside them scoring, story folding and For
you wait; trend clusters are matched by words. Drafting is the exception: it
runs whenever Ollama answers, so a PC switched on in the evening still drafts.

Everything here takes and returns naive UTC, like the database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.curator.config import CuratorSettings
from hub.curator.timeutils import local_to_utc

#: The window's check runs this often, counted from its start.
TICK = timedelta(minutes=30)
#: When the last scoring run ended, and whether it finished its work.
LAST_RUN_KEY = "last_score_run"
#: The last one that did: what Catch up asks about.
LAST_DONE_KEY = "last_score_done"


def _local(settings: CuratorSettings, now: datetime) -> datetime:
    return now.replace(tzinfo=UTC).astimezone(settings.tz).replace(tzinfo=None)


def in_window(settings: CuratorSettings, now: datetime) -> bool:
    """True when there is no window, or ``now`` is inside it."""
    times = settings.score_window_times
    if times is None:
        return True
    start, end = times
    at = _local(settings, now).time()
    return start <= at < end if start < end else (at >= start or at < end)


def window_end(settings: CuratorSettings, now: datetime) -> datetime | None:
    """When the window ``now`` is in closes; None with no window or outside it."""
    times = settings.score_window_times
    if times is None or not in_window(settings, now):
        return None
    start, end = times
    local = _local(settings, now)
    day = local.date()
    if start > end and local.time() >= start:
        day += timedelta(days=1)
    return local_to_utc(datetime.combine(day, end), settings.tz)


def next_check(settings: CuratorSettings, now: datetime) -> datetime | None:
    """The next half-hour mark, from the window's start, that falls inside it."""
    times = settings.score_window_times
    if times is None:
        return None
    start = times[0]
    local = _local(settings, now)
    # Yesterday's start, so a window running past midnight is counted from
    # the start it belongs to; then whole ticks forward past "now".
    mark = local_to_utc(datetime.combine(local.date() - timedelta(days=1), start), settings.tz)
    steps = (now - mark) // TICK + 1
    mark += TICK * steps
    for _ in range(24 * 2 + 2):
        if in_window(settings, mark):
            return mark
        mark += TICK
    return None


def describe(settings: CuratorSettings) -> str:
    times = settings.score_window_times
    if times is None:
        return ""
    start, end = times
    return f"{start:%H:%M}-{end:%H:%M}"


def ran_today(record: dict, settings: CuratorSettings, now: datetime) -> bool:
    """Whether a stored run record (``LAST_DONE_KEY``) finished today, local time."""
    finished = record.get("finished")
    if not finished:
        return False
    return _local(settings, datetime.fromisoformat(finished)).date() == _local(settings, now).date()
