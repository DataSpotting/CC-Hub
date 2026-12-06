"""The month calendar of posts, and the days in it with nothing going out.

A repeating series is one ``pending`` row -- its next run -- and the rows after
it only exist once that one fires. Shown as stored, a daily quote schedule
would be a single entry and every other day would look empty, so the calendar
*projects* each series forward with ``next_occurrence``, the function the
scheduler itself uses, and marks those entries as projected. Gap detection
counts them: a day the quote schedule covers is not a gap.

Days are local days in ``APP_TIMEZONE``; everything stored is naive UTC.
"""

from __future__ import annotations

import calendar
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from hub.posting.models import ScheduledPost
from hub.posting.services import automation_service
from hub.posting.services.posting_service import normalise_platforms
from hub.posting.services.recurrence import next_occurrence
from hub.posting.timeutils import local_day_start, to_local, to_utc

#: Projections per series in one window. 24 slots a day for a whole month is
#: 744, so this only stops something pathological, never a real schedule.
MAX_PROJECTIONS = 1000
#: How far ahead the dashboard looks for empty days.
GAP_WINDOW_DAYS = 14
#: US-style weeks, Sunday first.
FIRST_WEEKDAY = calendar.SUNDAY

#: Statuses that mean something went, or will go, out on that day.
LIVE_STATUSES = frozenset({"pending", "processing", "posted", "partial"})


@dataclass
class Entry:
    post_id: int
    when: datetime  # aware, local
    kind: str  # "scheduled", "projected" or "finished"
    status: str
    content_type: str
    label: str
    platforms: list[str]
    automation: bool = False
    curator: bool = False
    #: The Automation schedule it comes from, for its name and colour.
    schedule_id: int | None = None
    schedule_name: str | None = None

    @property
    def draggable(self) -> bool:
        # A projection is not a row, and the quote schedule's own post is
        # moved by the Automation page.
        return self.kind == "scheduled" and self.status == "pending" and not self.automation

    @property
    def counts(self) -> bool:
        return self.status in LIVE_STATUSES


@dataclass
class Day:
    day: date
    in_month: bool
    is_today: bool
    is_past: bool
    entries: list[Entry] = field(default_factory=list)

    @property
    def is_gap(self) -> bool:
        """Nothing goes out this day, and it is not too late to change that."""
        return self.in_month and not self.is_past and not any(e.counts for e in self.entries)


@dataclass
class Month:
    first: date
    weeks: list[list[Day]]
    previous: date
    next: date
    planned_by_type: Counter
    planned_by_platform: Counter
    finished_by_status: Counter

    @property
    def gaps(self) -> list[Day]:
        return [d for week in self.weeks for d in week if d.is_gap]

    @property
    def weekday_names(self) -> list[str]:
        return [calendar.day_abbr[(FIRST_WEEKDAY + i) % 7] for i in range(7)]


def _label(post: ScheduledPost) -> str:
    if post.custom_text:
        return post.custom_text
    if post.content_type == "custom_card":
        return ((post.options or {}).get("card") or {}).get("text") or "Quote card"
    if post.quote is not None:
        return post.quote.text
    if post.content_type in ("quote", "quote_image"):
        return "Quote from the rotation"
    return post.content_type.replace("_", " ")


def _entry(
    post: ScheduledPost, when_utc: datetime, kind: str, schedules: dict | None = None
) -> Entry:
    schedule = (schedules or {}).get(post.schedule_id)
    return Entry(
        post_id=post.id,
        when=to_local(when_utc),
        kind=kind,
        status=post.status if kind != "projected" else "pending",
        content_type=post.content_type,
        label=_label(post),
        platforms=list(normalise_platforms(post.platforms)),
        automation=bool(post.recurrence)
        and bool((post.options or {}).get(automation_service.AUTOMATION_FLAG)),
        curator=post.source == "news_curator" and post.external_ref is not None,
        schedule_id=post.schedule_id,
        schedule_name=schedule.name if schedule is not None else None,
    )


def projected_times(
    post: ScheduledPost, until_utc: datetime, schedule=None
) -> list[datetime]:
    """The runs of a series after its pending row, up to ``until_utc``.

    A schedule's series is walked by the schedule itself, so its end date,
    weeks or number of posts stop the projection where they stop the posts.
    """
    if not post.recurrence or post.status != "pending":
        return []
    times: list[datetime] = []
    after = post.scheduled_time
    limit = MAX_PROJECTIONS
    config = None
    if schedule is not None:
        config = automation_service.config_of(schedule)
        if config.end_kind == "posts":
            # The pending row is one of the posts still to go.
            limit = min(limit, max(0, config.end_posts - schedule.posts_sent - 1))
    while len(times) < limit:
        if config is not None:
            upcoming = automation_service.next_run(schedule, config, after=after)
        else:
            upcoming = next_occurrence(post.recurrence, after=after)
        if upcoming is None or upcoming > until_utc:
            break
        times.append(upcoming)
        after = upcoming
    return times


def entries_between(
    active: list[ScheduledPost],
    finished: list[ScheduledPost],
    start_utc: datetime,
    end_utc: datetime,
    schedules: dict | None = None,
) -> list[Entry]:
    """Every entry whose time falls in [start, end), projections included.

    ``schedules`` maps id to QuoteSchedule, for the series that belong to one.
    """
    schedules = schedules or {}
    entries: list[Entry] = []
    for post in active:
        if start_utc <= post.scheduled_time < end_utc:
            entries.append(_entry(post, post.scheduled_time, "scheduled", schedules))
        for when in projected_times(post, end_utc, schedules.get(post.schedule_id)):
            if start_utc <= when < end_utc:
                entries.append(_entry(post, when, "projected", schedules))
    for post in finished:
        when = post.posted_at or post.scheduled_time
        if start_utc <= when < end_utc:
            entries.append(_entry(post, when, "finished", schedules))
    entries.sort(key=lambda e: (e.when, e.post_id))
    return entries


#: Months the calendar will show. Outside them the month either side of the
#: shown one, or the grid's days around it, fall off the end of datetime.
MIN_YEAR, MAX_YEAR = 1970, 2999


def parse_month(raw: str | None, today: date) -> date:
    """``YYYY-MM`` to the first of that month; anything else is this month."""
    try:
        year, month = (int(part) for part in (raw or "").split("-"))
        first = date(year, month, 1)
    except ValueError:
        return today.replace(day=1)
    return first if MIN_YEAR <= first.year <= MAX_YEAR else today.replace(day=1)


def build_month(
    first: date,
    active: list[ScheduledPost],
    finished: list[ScheduledPost],
    *,
    now_utc: datetime,
    schedules: dict | None = None,
) -> Month:
    today = to_local(now_utc).date()
    grid = calendar.Calendar(FIRST_WEEKDAY).monthdatescalendar(first.year, first.month)
    start = local_day_start(grid[0][0])
    end = local_day_start(grid[-1][-1] + timedelta(days=1))

    by_day: dict[date, list[Entry]] = {}
    for entry in entries_between(active, finished, start, end, schedules):
        by_day.setdefault(entry.when.date(), []).append(entry)

    weeks = [
        [
            Day(
                day=d,
                in_month=d.month == first.month,
                is_today=d == today,
                is_past=d < today,
                entries=by_day.get(d, []),
            )
            for d in week
        ]
        for week in grid
    ]

    planned_type: Counter = Counter()
    planned_platform: Counter = Counter()
    finished_status: Counter = Counter()
    for week in weeks:
        for d in week:
            if not d.in_month:
                continue
            for e in d.entries:
                if e.kind == "finished":
                    finished_status[e.status] += 1
                elif not d.is_past:
                    planned_type[e.content_type] += 1
                    planned_platform.update(e.platforms)

    previous = (first - timedelta(days=1)).replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return Month(
        first=first,
        weeks=weeks,
        previous=previous,
        next=following,
        planned_by_type=planned_type,
        planned_by_platform=planned_platform,
        finished_by_status=finished_status,
    )


def upcoming_gaps(
    active: list[ScheduledPost],
    *,
    now_utc: datetime,
    days: int = GAP_WINDOW_DAYS,
    finished: list[ScheduledPost] | None = None,
    schedules: dict | None = None,
) -> list[date]:
    """Local days from today on, ``days`` of them, with nothing going out.

    Today counts as covered if something already went out earlier today.
    """
    today = to_local(now_utc).date()
    start = local_day_start(today)
    end = local_day_start(today + timedelta(days=days))
    covered: set[date] = {
        e.when.date()
        for e in entries_between(active, finished or [], start, end, schedules)
        if e.counts
    }
    return [today + timedelta(days=i) for i in range(days) if today + timedelta(days=i) not in covered]


def shift_local_days(when_utc: datetime, days: int) -> datetime:
    """Move a stored time by whole calendar days, keeping its local clock time.

    Adding 24-hour blocks in UTC would move a 9am post to 8am or 10am when the
    move crosses a daylight-saving change.
    """
    local = to_local(when_utc).replace(tzinfo=None)
    return to_utc(local + timedelta(days=days))


def summary_rows(counter: Counter, names: dict[str, str] | None = None) -> list[dict[str, Any]]:
    names = names or {}
    return [
        {"key": key, "name": names.get(key, key.replace("_", " ")), "count": count}
        for key, count in counter.most_common()
    ]
