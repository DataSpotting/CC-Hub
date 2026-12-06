"""Keeping schedules that share a platform apart.

Two schedules posting to the same account within minutes of each other look
like a bot on a loop, so it is not allowed at all: a schedule is not turned on
while any of its posts would land within ``MIN_GAP_MINUTES`` of a post from
another schedule that is on and shares a platform with it. Checked when it is
saved or switched on, not when it fires -- by then the only choices left are to
post late or not at all.

Both schedules are walked forward with ``automation_service.next_run`` -- the
function that decides real runs, start and end dates included -- over the next
``HORIZON_DAYS``. A year covers every pattern the form can make (quarterly,
every N days up to a year), and a busy daily schedule repeats daily, so
stopping at ``MAX_RUNS`` per schedule loses nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from hub.posting.models import QuoteSchedule
from hub.posting.services import automation_service
from hub.posting.services.platforms import registry
from hub.posting.services.settings_service import QuoteAutomation
from hub.posting.timeutils import format_local, utcnow

MIN_GAP_MINUTES = 30
HORIZON_DAYS = 366
MAX_RUNS = 3000


@dataclass(frozen=True)
class Clash:
    other: str
    platforms: tuple[str, ...]
    mine: datetime
    theirs: datetime

    def message(self) -> str:
        names = ", ".join(self.platforms)
        return (
            f"This would post to {names} within {MIN_GAP_MINUTES} minutes of "
            f"“{self.other}” ({format_local(self.mine)} and {format_local(self.theirs)}). "
            f"Schedules that share a platform must be at least {MIN_GAP_MINUTES} minutes "
            "apart: move a time slot, or untick the shared platform."
        )


def runs(
    schedule: QuoteSchedule, config: QuoteAutomation, *, now: datetime | None = None
) -> list[datetime]:
    """The schedule's runs over the horizon, as it would make them."""
    now = now or utcnow()
    until = now + timedelta(days=HORIZON_DAYS)
    left = MAX_RUNS
    if config.end_kind == "posts":
        left = min(left, max(0, config.end_posts - schedule.posts_sent))
    out: list[datetime] = []
    cursor = now
    while len(out) < left:
        when = automation_service.next_run(schedule, config, after=cursor)
        if when is None or when > until:
            break
        out.append(when)
        cursor = when
    return out


def _closest(mine: list[datetime], theirs: list[datetime], gap: timedelta) -> tuple[datetime, datetime] | None:
    """The first pair closer than ``gap``, walking both sorted lists once."""
    i = j = 0
    while i < len(mine) and j < len(theirs):
        if abs(mine[i] - theirs[j]) < gap:
            return mine[i], theirs[j]
        if mine[i] < theirs[j]:
            i += 1
        else:
            j += 1
    return None


def find_clash(
    schedule: QuoteSchedule,
    config: QuoteAutomation,
    others: list[QuoteSchedule],
    *,
    now: datetime | None = None,
) -> Clash | None:
    """The first clash between this schedule and any other that is on."""
    now = now or utcnow()
    gap = timedelta(minutes=MIN_GAP_MINUTES)
    mine: list[datetime] | None = None
    for other in others:
        if (other.id is not None and other.id == schedule.id) or not other.enabled:
            continue
        other_config = automation_service.config_of(other)
        shared = sorted(set(config.platforms) & set(other_config.platforms))
        if not shared:
            continue
        if mine is None:
            mine = runs(schedule, config, now=now)
        pair = _closest(mine, runs(other, other_config, now=now), gap)
        if pair is not None:
            names = tuple(
                registry.ADAPTERS[p].display_name if p in registry.ADAPTERS else p for p in shared
            )
            return Clash(other.name, names, *pair)
    return None
