"""When a repeating post fires.

Three forms are understood, all evaluated in ``APP_TIMEZONE`` so that "9am"
means 9am where the operator lives and keeps meaning that across a DST change:

    @slots 09:00,12:30                 every day, at those times
    @every mon,thu at 09:00            a day pattern, at those times
    0 9 * * *                          a standard cron expression

The pattern form exists because cron cannot say what a scheduling UI needs to
say. Two separate limits:

* **Times are a cross-product.** ``0,30 9,12 * * *`` means 9:00, 9:30, 12:00
  *and* 12:30 -- there is no cron that fires at 9:00 and 12:30 and nothing
  else. So a pattern carries an explicit list of times.
* **Some day rules have no cron at all.** Standard cron cannot express "every
  3 days" (``*/3`` in day-of-month restarts at each month boundary, leaving a
  one-day gap in February), "the 3rd Monday of the month", or "the last day of
  the month". Quartz adds ``MON#3`` and ``L`` for exactly these; rather than
  bolt a second cron dialect on, a pattern names its day rule outright.

Everything a pattern can express is therefore *(which days) x (which times)*.
That factoring is the whole design: one :class:`DayRule` decides whether a
given date qualifies, and :func:`next_occurrence` walks forward a day at a
time asking it. Adding a rule means one small class, not a new search.

Cron is still accepted, and is still the right thing for a series typed by
hand on Compose.
"""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from croniter import CroniterBadCronError, croniter

from hub.posting.timeutils import to_local, to_utc, utcnow

logger = logging.getLogger(__name__)

#: Marks a recurrence as a plain list of daily times.
SLOTS_PREFIX = "@slots "
#: Marks a recurrence as a day rule plus a list of times.
PATTERN_PREFIX = "@every "

#: How far the day walk looks before giving up. Comfortably past a quarter
#: (92 days) and past the longest interval an operator may set.
SEARCH_DAYS = 400
MAX_INTERVAL_DAYS = 365

#: Must match the width of ``scheduled_posts.recurrence``. An expression that
#: does not fit is rejected here, where the operator is told why, rather than
#: reaching the INSERT and surfacing as a 500 -- which is what a cron typed by
#: hand on Compose used to do.
MAX_RECURRENCE_LENGTH = 512

#: Occurrences sampled when estimating a cron's rate. Enough to span a few
#: cycles of a weekly pattern, so an uneven run of gaps averages out.
CRON_SAMPLES = 12

#: Steps a cron may take to get past the hour the clocks go back, whose
#: wall-clock times all lie in the past the second time round.
CRON_FOLD_STEPS = 200

WEEKDAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
QUARTER_FIRST_MONTHS = (1, 4, 7, 10)
QUARTER_LAST_MONTHS = (3, 6, 9, 12)

#: In an nth-weekday rule, "the last one this month" rather than a fixed index.
LAST = -1


# --- day rules -------------------------------------------------------------


class DayRule(ABC):
    """Decides whether a given calendar date is one this series runs on."""

    @abstractmethod
    def matches(self, day: date) -> bool: ...

    @abstractmethod
    def encode(self) -> str:
        """The text between ``@every`` and ``at``."""

    @abstractmethod
    def describe(self) -> str:
        """A phrase for the UI, e.g. "every Monday and Thursday"."""


@dataclass(frozen=True)
class EveryDay(DayRule):
    def matches(self, day: date) -> bool:
        return True

    def encode(self) -> str:
        return "day"

    def describe(self) -> str:
        return "every day"


@dataclass(frozen=True)
class EveryNDays(DayRule):
    """Every N days counted from a fixed anchor date.

    The anchor is part of the expression rather than the series row because
    otherwise "every 3 days" has no defined phase: which days it lands on
    would depend on when the series happened to be created, and would silently
    shift whenever the schedule was edited.
    """

    interval: int
    anchor: date

    def matches(self, day: date) -> bool:
        return day >= self.anchor and (day - self.anchor).days % self.interval == 0

    def encode(self) -> str:
        return f"{self.interval} days from {self.anchor.isoformat()}"

    def describe(self) -> str:
        if self.interval == 1:
            return "every day"
        if self.interval == 7:
            return "every week"
        return f"every {self.interval} days"


@dataclass(frozen=True)
class Weekdays(DayRule):
    """Specific days of the week. ``days`` are Monday=0, as ``date.weekday()``."""

    days: tuple[int, ...]

    def matches(self, day: date) -> bool:
        return day.weekday() in self.days

    def encode(self) -> str:
        return ",".join(WEEKDAY_CODES[d] for d in self.days)

    def describe(self) -> str:
        if tuple(self.days) == (0, 1, 2, 3, 4):
            return "every weekday"
        if tuple(self.days) == (5, 6):
            return "every weekend day"
        return "every " + _join([WEEKDAY_NAMES[d] for d in self.days])


@dataclass(frozen=True)
class MonthDays(DayRule):
    """Days of the month by number, and/or the last day whatever its number."""

    days: tuple[int, ...] = ()
    last: bool = False

    def matches(self, day: date) -> bool:
        if day.day in self.days:
            return True
        return self.last and day.day == _days_in_month(day)

    def encode(self) -> str:
        parts = [str(d) for d in self.days]
        if self.last:
            parts.append("last")
        return "month on " + ",".join(parts)

    def describe(self) -> str:
        parts = [_ordinal(d) for d in self.days]
        if self.last:
            parts.append("last day")
        return f"on the {_join(parts)} of each month"


@dataclass(frozen=True)
class NthWeekday(DayRule):
    """The nth (or last) given weekday of each month -- Quartz's ``MON#3``."""

    nth: int
    weekday: int

    def matches(self, day: date) -> bool:
        if day.weekday() != self.weekday:
            return False
        if self.nth == LAST:
            return day.day + 7 > _days_in_month(day)
        return (day.day - 1) // 7 + 1 == self.nth

    def encode(self) -> str:
        position = "last" if self.nth == LAST else _ordinal(self.nth)
        return f"month on {position} {WEEKDAY_CODES[self.weekday]}"

    def describe(self) -> str:
        position = "last" if self.nth == LAST else _ordinal(self.nth)
        return f"on the {position} {WEEKDAY_NAMES[self.weekday]} of each month"


@dataclass(frozen=True)
class Quarterly(DayRule):
    """The first or last day of each calendar quarter.

    Note the asymmetry: quarters *start* in January, April, July and October
    but *end* in March, June, September and December.
    """

    at_end: bool = False

    def matches(self, day: date) -> bool:
        if self.at_end:
            return day.month in QUARTER_LAST_MONTHS and day.day == _days_in_month(day)
        return day.month in QUARTER_FIRST_MONTHS and day.day == 1

    def encode(self) -> str:
        return "quarter on " + ("last" if self.at_end else "first")

    def describe(self) -> str:
        return "on the " + ("last" if self.at_end else "first") + " day of each quarter"


# --- the recurrence --------------------------------------------------------


@dataclass(frozen=True)
class Recurrence:
    """A day rule and the times of day it fires at."""

    rule: DayRule
    times: tuple[tuple[int, int], ...]

    def encode(self) -> str:
        """The canonical expression. Plain daily keeps the shorter spelling."""
        clock = ",".join(f"{hour:02d}:{minute:02d}" for hour, minute in self.times)
        if isinstance(self.rule, EveryDay):
            return SLOTS_PREFIX + clock
        return f"{PATTERN_PREFIX}{self.rule.encode()} at {clock}"

    def describe(self) -> str:
        clock = ", ".join(_format_time(h, m) for h, m in self.times)
        if isinstance(self.rule, EveryDay):
            return f"{len(self.times)} a day at {clock}"
        return f"{self.rule.describe()} at {clock}"


def parse_recurrence(expression: str | None) -> Recurrence | None:
    """Parse a slot list or day pattern. None means "not one of ours".

    Returning None is how callers tell a pattern from a cron expression, so a
    malformed pattern and a cron are deliberately indistinguishable here --
    :func:`is_valid_recurrence` is what reports a pattern as broken.
    """
    if not expression:
        return None

    text = expression.strip()

    if text.startswith(SLOTS_PREFIX):
        times = parse_times(text[len(SLOTS_PREFIX) :])
        return Recurrence(EveryDay(), times) if times else None

    if not text.startswith(PATTERN_PREFIX):
        return None

    head, separator, clock = text[len(PATTERN_PREFIX) :].rpartition(" at ")
    if not separator:
        logger.error("Recurrence %r has no 'at <times>' part", expression)
        return None

    rule = _parse_rule(head.strip())
    times = parse_times(clock)
    if rule is None or not times:
        logger.error("Could not parse recurrence %r", expression)
        return None

    return Recurrence(rule, times)


_INTERVAL_RE = re.compile(r"^(\d+) days? from (\d{4}-\d{2}-\d{2})$")
_NTH_RE = re.compile(r"^(?:(\d)(?:st|nd|rd|th)|(last)) ([a-z]{3})$")


def _parse_rule(head: str) -> DayRule | None:
    if head == "day":
        return EveryDay()

    interval = _INTERVAL_RE.match(head)
    if interval:
        count = int(interval.group(1))
        if not 1 <= count <= MAX_INTERVAL_DAYS:
            return None
        try:
            anchor = date.fromisoformat(interval.group(2))
        except ValueError:
            return None
        return EveryNDays(count, anchor)

    if head.startswith("quarter on "):
        position = head[len("quarter on ") :]
        if position not in ("first", "last"):
            return None
        return Quarterly(at_end=position == "last")

    if head.startswith("month on "):
        return _parse_month_rule(head[len("month on ") :])

    return _parse_weekdays(head)


def _parse_month_rule(rest: str) -> DayRule | None:
    # "3rd mon" is an nth-weekday; "1,15" and "last" are days of the month.
    nth = _NTH_RE.match(rest)
    if nth:
        index, is_last, code = nth.groups()
        if code not in WEEKDAY_CODES:
            return None
        if is_last:
            return NthWeekday(LAST, WEEKDAY_CODES.index(code))
        if not 1 <= int(index) <= 5:
            return None
        return NthWeekday(int(index), WEEKDAY_CODES.index(code))

    days: set[int] = set()
    last = False
    for piece in rest.split(","):
        piece = piece.strip()
        if piece == "last":
            last = True
            continue
        if not piece.isdigit() or not 1 <= int(piece) <= 31:
            return None
        days.add(int(piece))

    if not days and not last:
        return None
    return MonthDays(tuple(sorted(days)), last)


def _parse_weekdays(head: str) -> DayRule | None:
    days: set[int] = set()
    for piece in head.split(","):
        piece = piece.strip()
        if piece not in WEEKDAY_CODES:
            return None
        days.add(WEEKDAY_CODES.index(piece))
    return Weekdays(tuple(sorted(days))) if days else None


def parse_times(text: str) -> tuple[tuple[int, int], ...]:
    """Parse "09:00,12:30" into sorted, deduplicated (hour, minute) pairs.

    An empty tuple means unusable -- either nothing was given, or something in
    the list was not a time. A partly-valid list is never salvaged: silently
    dropping a slot would change when a live series posts.
    """
    parsed: set[tuple[int, int]] = set()

    for piece in text.split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            hour_text, minute_text = piece.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except ValueError:
            logger.error("Bad time %r in recurrence", piece)
            return ()
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            logger.error("Time %r is out of range in recurrence", piece)
            return ()
        parsed.add((hour, minute))

    return tuple(sorted(parsed))


# --- evaluation ------------------------------------------------------------


def next_occurrence(
    expression: str | None, *, after: datetime | None = None
) -> datetime | None:
    """Next fire time for a recurrence, as naive UTC.

    Accepts a pattern or a cron expression. Both are evaluated in
    ``APP_TIMEZONE``.
    """
    if not expression:
        return None

    floor = after or utcnow()
    parsed = parse_recurrence(expression)
    if parsed is not None:
        return _next_pattern_occurrence(parsed, _local_wall_clock(floor), floor)

    try:
        iterator = croniter(expression, _local_wall_clock(floor))
        # Bounded: a once-a-minute cron needs at most 60 steps to leave the
        # repeated hour, and nothing else needs more than one.
        for _ in range(CRON_FOLD_STEPS):
            candidate = to_utc(iterator.get_next(datetime))
            if candidate > floor:
                return candidate
    except (CroniterBadCronError, ValueError, KeyError) as exc:
        logger.error("Bad cron expression %r: %s", expression, exc)
        return None
    logger.error("No occurrence of %r after %s", expression, floor)
    return None


def _next_pattern_occurrence(
    recurrence: Recurrence, base_local: datetime, floor: datetime | None = None
) -> datetime | None:
    """Walk forward a day at a time until the rule matches and a time is left.

    Deliberately a linear scan rather than per-rule date arithmetic: one
    correct search beats six chances to get an edge case wrong, and the cost
    is at most a few hundred comparisons once per fire.

    Works in naive local wall-clock time for the same reason the cron path
    does -- the UTC offset is applied only once the date and time are settled,
    so 9am stays 9am across a DST change instead of drifting an hour.

    ``floor`` is the same moment in UTC, and the answer is always after it.
    The wall-clock test alone is not enough in the hour the clocks go back:
    at 01:12 the second time round, 01:30 is later on the clock but its UTC
    (the first 01:30) is an hour in the past -- and a "next" time in the past
    fires at once, computes the same past time again, and posts in a loop
    until the clock reaches 02:00. That slot has already fired once that
    night, so it is skipped rather than fired a second time.
    """
    for offset in range(SEARCH_DAYS):
        day = (base_local + timedelta(days=offset)).date()
        if not recurrence.rule.matches(day):
            continue
        for hour, minute in recurrence.times:
            candidate = datetime.combine(day, time(hour=hour, minute=minute))
            if candidate > base_local:
                when = to_utc(candidate)
                if floor is None or when > floor:
                    return when

    logger.error(
        "No occurrence of %r within %d days", recurrence.encode(), SEARCH_DAYS
    )
    return None


def preview_occurrences(expression: str | None, count: int = 5) -> list[datetime]:
    """The next N fire times, as naive UTC. Used by the Automation page."""
    if not expression:
        return []

    if parse_recurrence(expression) is None:
        try:
            croniter(expression)
        except (CroniterBadCronError, ValueError, KeyError) as exc:
            logger.error("Bad cron expression %r: %s", expression, exc)
            return []

    # Each from the one before, through next_occurrence, so the preview steps
    # over the repeated hour exactly as the scheduler will.
    results: list[datetime] = []
    cursor = utcnow()
    for _ in range(count):
        nxt = next_occurrence(expression, after=cursor)
        if nxt is None:
            break
        results.append(nxt)
        cursor = nxt
    return results


def occurrences_per_month(expression: str | None) -> float:
    """Roughly how many posts a month this recurrence produces.

    Used for the "days of runway" estimate against the quote pool. Counted
    over a 90-day window rather than derived per rule, so an irregular pattern
    (months of differing length, a quarter boundary) averages out instead of
    being guessed at.
    """
    parsed = parse_recurrence(expression)
    if parsed is None:
        # Averaged over the whole run of samples, not read off the first gap.
        # A cron's gaps are not all equal: "0 9 * * mon,tue" goes one day, then
        # six, so the first gap alone reported 30 a month against an actual 8.6
        # -- and that number is what the runway estimate divides the pool by.
        times = preview_occurrences(expression, CRON_SAMPLES)
        if len(times) < 2:
            return 0.0
        span_days = (times[-1] - times[0]).total_seconds() / 86400
        if span_days <= 0:
            return 0.0
        return (len(times) - 1) * 30.0 / span_days

    start = _local_wall_clock().date()
    matching = sum(
        1
        for offset in range(90)
        if parsed.rule.matches(start + timedelta(days=offset))
    )
    return matching * len(parsed.times) / 3


def describe_recurrence(expression: str | None) -> str:
    """A human-readable summary, for the UI."""
    if not expression:
        return "One-off"

    parsed = parse_recurrence(expression)
    if parsed is not None:
        return parsed.describe()

    return f"cron: {expression}"


def is_valid_recurrence(expression: str | None) -> bool:
    """True for a usable pattern or cron expression."""
    if not expression:
        return False

    if len(expression.strip()) > MAX_RECURRENCE_LENGTH:
        logger.error(
            "Recurrence is %d characters, over the %d the column holds",
            len(expression.strip()),
            MAX_RECURRENCE_LENGTH,
        )
        return False

    if expression.strip().startswith((SLOTS_PREFIX.strip(), PATTERN_PREFIX.strip())):
        return parse_recurrence(expression) is not None

    try:
        croniter(expression)
        return True
    except (CroniterBadCronError, ValueError, KeyError):
        return False


def format_recurrence(rule: DayRule, slots: list[str]) -> str:
    """Canonical expression for a day rule and a list of ``"HH:MM"`` strings.

    Empty when the times are unusable, which callers treat as "no schedule"
    rather than scheduling something they did not mean.
    """
    times = parse_times(",".join(slots))
    return Recurrence(rule, times).encode() if times else ""


# --- helpers ---------------------------------------------------------------


def _local_wall_clock(after: datetime | None = None) -> datetime:
    """Local time as a *naive* wall-clock reading.

    croniter must be given a naive datetime here. Handed an aware one it does
    absolute-duration arithmetic across a DST transition, so "0 9 * * *"
    advancing over the November fall-back lands on 10:00 rather than 9:00.
    Naive input makes it do calendar arithmetic -- "the next 9 o'clock" -- and
    to_utc then applies whichever offset is in force on that date, which is
    what a daily 9am schedule means. The pattern walk relies on the same
    property.
    """
    return to_local(after or utcnow()).replace(tzinfo=None)


def _days_in_month(day: date) -> int:
    return monthrange(day.year, day.month)[1]


def _format_time(hour: int, minute: int) -> str:
    suffix = "am" if hour < 12 else "pm"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute:02d}{suffix}"


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _join(parts: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]
