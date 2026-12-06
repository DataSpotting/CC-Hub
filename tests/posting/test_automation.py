"""Quote automation: slot recurrences, configuration, and the managed series."""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from itertools import pairwise

import pytest
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import QuoteSchedule, ScheduledPost
from hub.posting.services import automation_service
from hub.posting.services.recurrence import (
    MAX_RECURRENCE_LENGTH,
    EveryDay,
    describe_recurrence,
    format_recurrence,
    is_valid_recurrence,
    next_occurrence,
    occurrences_per_month,
    parse_recurrence,
    preview_occurrences,
)
from hub.posting.services.settings_service import (
    DEFAULT_SLOTS,
    MAX_SLOTS,
    QuoteAutomation,
    get_quote_automation,
    normalise_slots,
)
from hub.posting.timeutils import to_local, to_utc, utcnow


def local_times(
    expression: str,
    count: int,
    *,
    fmt: str = "%H:%M",
    after: datetime | None = None,
) -> list[str]:
    """Upcoming fire times, in local time.

    Pass ``after`` whenever the assertion is about the exact sequence. Read off
    the real clock, "the next four runs of 09:00 and 12:30" starts at 12:30 for
    three and a half hours a day, and anything naming a date stops being true
    once that date passes.
    """
    if after is None:
        return [
            to_local(t).strftime(fmt) for t in preview_occurrences(expression, count)
        ]

    times: list[str] = []
    cursor = after
    for _ in range(count):
        cursor = next_occurrence(expression, after=cursor)
        if cursor is None:
            break
        times.append(to_local(cursor).strftime(fmt))
    return times


#: A Tuesday, so a weekday pattern has a full week ahead of it, and early
#: enough in the day that a morning slot is still to come.
PINNED = datetime(2026, 9, 22, 6, 0)


async def _start(session, config: QuoteAutomation):
    """Save a new schedule and make its series match, as saving the form does."""
    schedule = await automation_service.save(session, config)
    return schedule, await automation_service.apply(session, schedule)


async def _resave(session, schedule, config: QuoteAutomation):
    await automation_service.save(session, config, schedule=schedule)
    return await automation_service.apply(session, schedule)


async def _head(session, schedule_id):
    return await automation_service.find_managed_series(session, schedule_id)


# --- slot recurrence format ---


def test_format_and_parse_round_trip():
    expression = format_recurrence(EveryDay(), ["09:00", "12:30"])
    assert expression == "@slots 09:00,12:30"
    assert parse_recurrence(expression).times == ((9, 0), (12, 30))


def test_slots_are_sorted_and_deduplicated_on_parse():
    parsed = parse_recurrence("@slots 18:00,09:00,18:00,12:30")
    assert parsed.times == ((9, 0), (12, 30), (18, 0))


def test_a_cron_expression_is_not_a_pattern():
    """parse_recurrence returning None is how the two recurrence kinds are
    told apart, so a cron must not accidentally parse as a pattern."""
    assert parse_recurrence("0 9 * * *") is None
    assert parse_recurrence(None) is None
    assert parse_recurrence("") is None


@pytest.mark.parametrize(
    "bad", ["@slots 25:00", "@slots 09:99", "@slots nonsense", "@slots ", "@slots :"]
)
def test_malformed_slot_lists_are_rejected(bad):
    assert parse_recurrence(bad) is None
    assert not is_valid_recurrence(bad)


def test_a_partly_valid_slot_list_is_rejected_whole():
    """Dropping just the bad slot would quietly change when a live series
    posts, which is worse than refusing the edit."""
    assert parse_recurrence("@slots 09:00,99:99") is None


def test_both_recurrence_kinds_validate():
    assert is_valid_recurrence("@slots 09:00,12:00")
    assert is_valid_recurrence("0 9 * * *")
    assert not is_valid_recurrence("")
    assert not is_valid_recurrence("total nonsense")


def test_slots_express_what_cron_cannot():
    """The reason this format exists.

    Cron cannot fire at 9:00 and 12:30 and nothing else: "0,30 9,12 * * *"
    means the cross-product, so it also fires at 9:30 and 12:00.
    """
    assert local_times("@slots 09:00,12:30", 4, after=to_utc(PINNED)) == [
        "09:00",
        "12:30",
        "09:00",
        "12:30",
    ]


def test_next_occurrence_walks_slots_in_order():
    base = to_utc(datetime(2026, 9, 22, 8, 0, 0))
    first = next_occurrence("@slots 09:00,12:30,18:00", after=base)
    assert to_local(first).strftime("%H:%M") == "09:00"

    second = next_occurrence("@slots 09:00,12:30,18:00", after=first)
    assert to_local(second).strftime("%H:%M") == "12:30"


def test_the_last_slot_rolls_to_the_next_day():
    base = to_utc(datetime(2026, 9, 22, 18, 0, 0))
    nxt = next_occurrence("@slots 09:00,18:00", after=base)
    local = to_local(nxt)
    assert local.strftime("%H:%M") == "09:00"
    assert local.day == 23


def test_firing_exactly_on_a_slot_advances_past_it():
    """Otherwise a series would re-fire the slot it just ran."""
    base = to_utc(datetime(2026, 9, 22, 9, 0, 0))
    nxt = next_occurrence("@slots 09:00,12:00", after=base)
    assert to_local(nxt).strftime("%H:%M") == "12:00"


def test_a_single_slot_repeats_daily():
    base = to_utc(datetime(2026, 9, 22, 10, 0, 0))
    nxt = next_occurrence("@slots 09:00", after=base)
    local = to_local(nxt)
    assert local.strftime("%H:%M") == "09:00"
    assert local.day == 23


@pytest.mark.parametrize(
    "start", ["2026-10-31", "2026-11-01", "2026-03-07", "2026-03-08"]
)
def test_slots_hold_their_local_time_across_dst(start):
    """Same guarantee the cron path has: 9am stays 9am."""
    base = to_utc(datetime.strptime(f"{start} 08:00:00", "%Y-%m-%d %H:%M:%S"))
    nxt = next_occurrence("@slots 09:00", after=base)
    assert to_local(nxt).strftime("%H:%M") == "09:00"


def test_describe_reads_as_a_sentence():
    assert describe_recurrence("@slots 09:00,12:00,15:00,18:00") == (
        "4 a day at 9:00am, 12:00pm, 3:00pm, 6:00pm"
    )
    assert describe_recurrence(None) == "One-off"
    assert "cron" in describe_recurrence("0 9 * * *")


# --- day rules ---
#
# The point of these is the set of schedules standard cron cannot express at
# all: every N days across a month boundary, the nth weekday of a month, and
# the last day of a month.


@pytest.mark.parametrize(
    "expression",
    [
        "@slots 09:00,12:30",
        "@every 3 days from 2026-09-22 at 09:00",
        "@every mon,thu at 09:00,18:00",
        "@every month on 1,15 at 09:00",
        "@every month on last at 18:00",
        "@every month on 3rd mon at 09:00",
        "@every month on last fri at 17:00",
        "@every quarter on first at 09:00",
        "@every quarter on last at 17:00",
    ],
)
def test_every_pattern_round_trips_through_its_canonical_form(expression):
    """What is written to the database must parse back to the same thing, or
    a saved schedule would drift from the one that was chosen."""
    assert parse_recurrence(expression).encode() == expression
    assert is_valid_recurrence(expression)


def test_every_day_is_written_in_the_shorter_form():
    """Two spellings of "daily" would both be valid; only one is written."""
    assert parse_recurrence("@every day at 09:00").encode() == "@slots 09:00"


@pytest.mark.parametrize(
    "bad",
    [
        "@every xyz at 09:00",
        "@every mon",
        "@every month on 9th mon at 09:00",
        "@every month on 0 at 09:00",
        "@every month on 32 at 09:00",
        "@every month on at 09:00",
        "@every quarter on tuesday at 09:00",
        "@every 0 days from 2026-01-01 at 09:00",
        "@every 400 days from 2026-01-01 at 09:00",
        "@every 3 days from 2026-13-01 at 09:00",
        "@every 3 days at 09:00",
    ],
)
def test_malformed_patterns_are_rejected(bad):
    assert parse_recurrence(bad) is None
    assert not is_valid_recurrence(bad)


def test_every_n_days_keeps_its_stride_across_a_month_boundary():
    """The gap cron cannot close: "*/3" in day-of-month restarts at the 1st,
    so 31 Jan is followed by 1 Feb rather than 3 Feb."""
    days = local_times(
        "@every 3 days from 2026-09-22 at 09:00",
        6,
        fmt="%Y-%m-%d",
        after=to_utc(PINNED),
    )
    stamps = [datetime.strptime(d, "%Y-%m-%d") for d in days]
    assert all((later - earlier).days == 3 for earlier, later in pairwise(stamps))
    assert len({d.month for d in stamps}) > 1, "never crossed a month boundary"


def test_every_n_days_counts_from_its_anchor_not_from_today():
    """The anchor is in the expression so the phase cannot drift when the
    schedule is re-saved."""
    odd = local_times(
        "@every 2 days from 2026-09-21 at 09:00", 3, fmt="%Y-%m-%d",
        after=to_utc(PINNED),
    )
    even = local_times(
        "@every 2 days from 2026-09-22 at 09:00", 3, fmt="%Y-%m-%d",
        after=to_utc(PINNED),
    )
    assert odd != even


def test_an_anchor_in_the_future_is_not_fired_before_it_arrives():
    nxt = next_occurrence(
        "@every 5 days from 2027-03-01 at 09:00", after=to_utc(PINNED)
    )
    assert to_local(nxt).date() == date(2027, 3, 1)


def test_weekdays_fire_only_on_the_days_chosen():
    days = {
        to_local(t).strftime("%a") for t in preview_occurrences("@every mon,thu at 09:00", 8)
    }
    assert days == {"Mon", "Thu"}


def test_weekday_slots_multiply_out():
    """Two weekdays and two times is four posts a week, in order."""
    runs = local_times(
        "@every mon,thu at 09:00,18:00", 4, fmt="%a %H:%M", after=to_utc(PINNED)
    )
    assert [r.split()[1] for r in runs] == ["09:00", "18:00", "09:00", "18:00"]
    assert len({r.split()[0] for r in runs}) == 2


def test_month_days_fire_on_those_dates():
    # Pinned after the 15th, so the next run is the 1st of next month.
    dates = local_times(
        "@every month on 1,15 at 09:00", 4, fmt="%d",
        after=to_utc(datetime(2026, 9, 16, 6, 0)),
    )
    assert dates == ["01", "15", "01", "15"]


def test_the_last_day_of_the_month_tracks_the_month_length():
    """Quartz's "L". No cron can express it: a fixed 31 skips February."""
    dates = local_times(
        "@every month on last at 09:00", 6, fmt="%Y-%m-%d", after=to_utc(PINNED)
    )
    for text in dates:
        day = date.fromisoformat(text)
        assert day.day == monthrange(day.year, day.month)[1]


def test_a_month_day_that_some_months_lack_simply_skips_them():
    months = {
        to_local(t).month for t in preview_occurrences("@every month on 31 at 09:00", 6)
    }
    assert 2 not in months  # February never has a 31st
    assert 11 not in months  # nor does November


def test_the_nth_weekday_of_the_month():
    """Quartz's "MON#3", which standard cron has no syntax for."""
    for when in preview_occurrences("@every month on 3rd mon at 09:00", 5):
        local = to_local(when)
        assert local.strftime("%a") == "Mon"
        assert 15 <= local.day <= 21  # the third Monday can only land here


def test_the_last_weekday_of_the_month():
    for when in preview_occurrences("@every month on last fri at 17:00", 5):
        local = to_local(when).date()
        assert local.strftime("%a") == "Fri"
        assert local.day + 7 > monthrange(local.year, local.month)[1]


def test_a_fifth_weekday_skips_the_months_without_one():
    """Not every month has a fifth Monday, and the ones that do are irregular
    -- so the walk must skip rather than fall back to the fourth."""
    for when in preview_occurrences("@every month on 5th mon at 09:00", 4):
        local = to_local(when)
        assert local.strftime("%a") == "Mon"
        assert local.day >= 29


def test_quarters_start_in_january_april_july_and_october():
    for when in preview_occurrences("@every quarter on first at 09:00", 4):
        local = to_local(when)
        assert local.month in (1, 4, 7, 10)
        assert local.day == 1


def test_quarters_end_in_march_june_september_and_december():
    """The asymmetry worth a test: quarters start in Jan but end in Mar."""
    for when in preview_occurrences("@every quarter on last at 17:00", 4):
        local = to_local(when).date()
        assert local.month in (3, 6, 9, 12)
        assert local.day == monthrange(local.year, local.month)[1]


@pytest.mark.parametrize(
    "expression",
    [
        "@every 3 days from 2026-01-01 at 09:00",
        "@every mon,thu at 09:00",
        "@every month on 3rd mon at 09:00",
        "@every quarter on first at 09:00",
    ],
)
@pytest.mark.parametrize("start", ["2026-10-31", "2026-11-01", "2026-03-07"])
def test_every_pattern_holds_its_local_time_across_dst(expression, start):
    """Same guarantee the daily path has, for every day rule: 9am stays 9am."""
    base = to_utc(datetime.strptime(f"{start} 08:00:00", "%Y-%m-%d %H:%M:%S"))
    assert to_local(next_occurrence(expression, after=base)).strftime("%H:%M") == "09:00"


def test_preview_is_strictly_increasing_for_a_sparse_rule():
    """A rule that matches a handful of days a year still has to advance --
    each step has to start from the last occurrence, not from now."""
    times = preview_occurrences("@every quarter on first at 09:00", 6)
    assert len(times) == 6
    assert times == sorted(times)
    assert len(set(times)) == 6


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("@slots 09:00,12:00", 60),
        ("@every mon,thu at 09:00", 8.7),
        ("@every month on 1,15 at 09:00", 2),
        ("@every quarter on first at 09:00", 0.3),
    ],
)
def test_posting_rate_is_estimated_for_the_runway_figure(expression, expected):
    assert occurrences_per_month(expression) == pytest.approx(expected, abs=0.5)


@pytest.mark.parametrize(
    ("cron", "expected"),
    [
        ("0 9 * * *", 30.0),
        ("0 9,21 * * *", 60.0),
        ("0 9 * * mon", 30 / 7),
        # Gaps of one day then six: the reason a single gap is not enough.
        ("0 9 * * mon,tue", 60 / 7),
        ("0 9 * * mon-fri", 150 / 7),
        ("0 9 1 * *", 1.0),
    ],
)
def test_an_uneven_cron_is_averaged_not_read_off_its_first_gap(cron, expected):
    """The runway estimate divides the pool by this number.

    Taken from the first gap alone, "0 9 * * mon,tue" reported 30 posts a
    month against an actual 8.6 -- so the pool looked like it would run dry
    three and a half times sooner than it does.
    """
    assert occurrences_per_month(cron) == pytest.approx(expected, rel=0.1)


def test_patterns_describe_themselves_for_the_ui():
    assert describe_recurrence("@every 3 days from 2026-01-01 at 09:00") == (
        "every 3 days at 9:00am"
    )
    assert describe_recurrence("@every mon,thu at 09:00,18:00") == (
        "every Monday and Thursday at 9:00am, 6:00pm"
    )
    assert describe_recurrence("@every mon,tue,wed,thu,fri at 07:30") == (
        "every weekday at 7:30am"
    )
    assert describe_recurrence("@every month on 1,15,last at 09:00") == (
        "on the 1st, 15th and last day of each month at 9:00am"
    )
    assert describe_recurrence("@every month on 3rd mon at 09:00") == (
        "on the 3rd Monday of each month at 9:00am"
    )
    assert describe_recurrence("@every month on last fri at 17:00") == (
        "on the last Friday of each month at 5:00pm"
    )
    assert describe_recurrence("@every quarter on first at 09:00") == (
        "on the first day of each quarter at 9:00am"
    )


# --- slot normalisation ---


def test_normalise_sorts_pads_and_deduplicates():
    assert normalise_slots(["18:00", "9:00", "09:00", "12:5"]) == [
        "09:00",
        "12:05",
        "18:00",
    ]


def test_normalise_drops_junk_rather_than_raising():
    """A malformed slot should lose that slot, not the whole form."""
    assert normalise_slots(["09:00", "", "  ", "nope", "25:00", "12:00"]) == [
        "09:00",
        "12:00",
    ]


def test_normalise_of_nothing_is_empty():
    assert normalise_slots([]) == []
    assert normalise_slots(["", " "]) == []


# --- configuration ---


def test_defaults_match_the_four_a_day_example():
    config = QuoteAutomation()
    assert config.slots == DEFAULT_SLOTS
    assert config.cooldown_days == 180
    assert config.enabled is False
    assert config.recurrence == "@slots 09:00,12:00,15:00,18:00"


def test_a_sound_configuration_has_no_problems():
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    assert config.validate() == []


def test_enabling_with_no_platforms_is_rejected():
    config = QuoteAutomation(enabled=True, platforms={})
    assert any("platform" in p for p in config.validate())


def test_reddit_without_a_subreddit_is_rejected():
    config = QuoteAutomation(enabled=True, platforms={"reddit": {}})
    assert any("subreddit" in p for p in config.validate())


def test_reddit_with_a_subreddit_is_accepted():
    config = QuoteAutomation(enabled=True, platforms={"reddit": {"subreddit": "quotes"}})
    assert config.validate() == []


def test_no_slots_is_rejected():
    assert any("time slot" in p for p in QuoteAutomation(slots=[]).validate())


@pytest.mark.parametrize("cooldown", [-1, 4000])
def test_absurd_cooldowns_are_rejected(cooldown):
    assert QuoteAutomation(cooldown_days=cooldown).validate()


def test_unknown_preset_is_rejected():
    assert QuoteAutomation(image_preset="hexagon").validate()


# --- frequency, as the form sets it ---


def test_the_default_frequency_is_plain_daily():
    assert QuoteAutomation().recurrence == "@slots 09:00,12:00,15:00,18:00"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            QuoteAutomation(
                frequency="interval",
                interval_days=10,
                start_date="2026-01-01",
                slots=["08:00"],
            ),
            "@every 10 days from 2026-01-01 at 08:00",
        ),
        (
            QuoteAutomation(
                frequency="weekly", weekdays=["thu", "mon"], slots=["09:00", "18:00"]
            ),
            "@every mon,thu at 09:00,18:00",
        ),
        (
            QuoteAutomation(
                frequency="monthly", month_days=["15", "1", "last"], slots=["09:00"]
            ),
            "@every month on 1,15,last at 09:00",
        ),
        (
            QuoteAutomation(
                frequency="nth", nth="3", nth_weekday="mon", slots=["09:00"]
            ),
            "@every month on 3rd mon at 09:00",
        ),
        (
            QuoteAutomation(
                frequency="nth", nth="last", nth_weekday="fri", slots=["17:00"]
            ),
            "@every month on last fri at 17:00",
        ),
        (
            QuoteAutomation(
                frequency="quarterly", quarter_day="last", slots=["17:00"]
            ),
            "@every quarter on last at 17:00",
        ),
    ],
)
def test_each_frequency_builds_its_recurrence(config, expected):
    assert config.recurrence == expected
    assert config.validate() == []


def test_fields_belonging_to_other_frequencies_are_ignored():
    """Switching frequency in the form must not be tripped up by whatever was
    left in the panels that are now hidden."""
    config = QuoteAutomation(
        frequency="weekly",
        weekdays=["fri"],
        slots=["09:00"],
        interval_days=999,  # invalid, but belongs to a frequency not in use
        month_days=[],
        nth="nonsense",
    )
    assert config.recurrence == "@every fri at 09:00"
    assert config.validate() == []


@pytest.mark.parametrize(
    "config",
    [
        QuoteAutomation(frequency="weekly", weekdays=[]),
        QuoteAutomation(frequency="weekly", weekdays=["funday"]),
        QuoteAutomation(frequency="monthly", month_days=[]),
        QuoteAutomation(frequency="monthly", month_days=["40"]),
        QuoteAutomation(frequency="interval", interval_days=0),
        QuoteAutomation(frequency="interval", interval_days=9999),
        QuoteAutomation(frequency="nth", nth="7", nth_weekday="mon"),
        QuoteAutomation(frequency="nth", nth="3", nth_weekday="funday"),
        QuoteAutomation(frequency="quarterly", quarter_day="middle"),
        QuoteAutomation(frequency="fortnightly"),
    ],
)
def test_an_incomplete_frequency_is_reported_not_silently_daily(config):
    """The dangerous failure would be falling back to daily: a schedule meant
    to post once a quarter would post thirty times a month instead."""
    assert config.validate()
    assert config.recurrence == ""


def test_a_missing_anchor_falls_back_to_today():
    """An interval schedule saved before start_date existed still has to run."""
    config = QuoteAutomation(
        frequency="interval", interval_days=4, start_date=None, slots=["09:00"]
    )
    assert config.anchor_date == to_local(utcnow()).date()
    assert config.validate() == []
    assert next_occurrence(config.recurrence) is not None


async def test_a_configuration_stored_before_frequencies_existed_still_loads(session):
    """The rows written by the previous version carry no frequency fields; the
    defaults have to reproduce exactly what that version scheduled."""
    from hub.posting.models import AppSetting
    from hub.posting.services.settings_service import QUOTE_AUTOMATION_KEY

    session.add(
        AppSetting(
            key=QUOTE_AUTOMATION_KEY,
            value={"enabled": True, "slots": ["07:00", "19:00"], "cooldown_days": 90},
        )
    )
    await session.commit()

    loaded = await get_quote_automation(session)
    assert loaded.frequency == "daily"
    assert loaded.recurrence == "@slots 07:00,19:00"


async def test_a_frequency_configuration_round_trips(session):
    config = QuoteAutomation(
        enabled=True,
        frequency="nth",
        nth="2",
        nth_weekday="wed",
        slots=["07:30"],
        platforms={"bluesky": {}},
    )
    schedule = await automation_service.save(session, config)

    loaded = automation_service.config_of(schedule)
    assert loaded == config
    assert loaded.recurrence == "@every month on 2nd wed at 07:30"


async def test_configuration_round_trips(session):
    config = QuoteAutomation(
        enabled=True,
        slots=["06:30", "21:45"],
        cooldown_days=45,
        content_type="quote",
        image_preset="portrait",
        platforms={"bluesky": {}, "reddit": {"subreddit": "quotes"}},
        author_ids=[7, 9],
        author_fields=["Philosophy"],
        rotation="pool",
        starts_on="2030-01-01",
        end_kind="posts",
        end_posts=12,
    )
    schedule_id = (await automation_service.save(session, config)).id
    await session.rollback()

    loaded = automation_service.config_of(await session.get(QuoteSchedule, schedule_id))
    assert loaded == config


async def test_a_single_author_from_before_becomes_a_list_of_one():
    from hub.posting.services.settings_service import automation_from_dict

    assert automation_from_dict({"author_id": 7}).author_ids == [7]
    assert automation_from_dict({"author_id": None}).author_ids == []
    assert automation_from_dict({"author_fields": ["Philosophy", "Nonsense"]}).author_fields == ["Philosophy"]


async def test_missing_configuration_falls_back_to_defaults(session):
    assert await get_quote_automation(session) == QuoteAutomation()


async def test_an_unknown_stored_field_is_ignored(session):
    """Adding a field later must not break a database written by an older
    version, and neither must removing one."""
    from hub.posting.models import AppSetting
    from hub.posting.services.settings_service import QUOTE_AUTOMATION_KEY

    session.add(
        AppSetting(
            key=QUOTE_AUTOMATION_KEY,
            value={"enabled": True, "slots": ["07:00"], "retired_option": "x"},
        )
    )
    await session.commit()

    loaded = await get_quote_automation(session)
    assert loaded.enabled is True
    assert loaded.slots == ["07:00"]


# --- the managed series ---


async def test_enabling_creates_one_pending_head(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, head = await _start(session, config)

    assert head is not None
    assert head.status == "pending"
    assert head.source == "recurring_quote"
    assert head.recurrence == config.recurrence
    assert head.options["automation"] is True
    assert head.schedule_id == schedule.id
    assert head.scheduled_time > utcnow()
    assert schedule.started_at is not None and schedule.posts_sent == 0


async def test_applying_twice_does_not_duplicate_the_series(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, first = await _start(session, config)
    second = await automation_service.apply(session, schedule)

    assert first.id == second.id

    pending = (
        (
            await session.execute(
                select(ScheduledPost).where(ScheduledPost.status == "pending")
            )
        )
        .scalars()
        .all()
    )
    assert len(pending) == 1


async def test_two_schedules_run_two_series(session):
    one, first = await _start(session, QuoteAutomation(enabled=True, slots=["08:00"], platforms={"bluesky": {}}))
    two, second = await _start(session, QuoteAutomation(enabled=True, slots=["20:00"], platforms={"mastodon": {}}))

    assert first.id != second.id
    assert (await _head(session, one.id)).id == first.id
    assert (await _head(session, two.id)).id == second.id

    await automation_service.turn_off(session, one)
    assert await _head(session, one.id) is None
    assert (await _head(session, two.id)).id == second.id, "turning one off leaves the other running"


async def test_resaving_unrelated_settings_does_not_move_the_next_run(session):
    """Changing the cooldown should not push the next post back."""
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    original_time = head.scheduled_time

    config.cooldown_days = 30
    again = await _resave(session, schedule, config)

    assert again.scheduled_time == original_time
    assert again.cooldown_days == 30


async def test_adding_an_earlier_slot_brings_the_next_run_forward(session):
    """Slots are relative to now, so the test computes them from the clock.

    Picking fixed times would be flaky: adding a slot that has already passed
    today correctly does *not* move the next run, which is the behaviour an
    earlier version of this test mistook for a bug.
    """
    local_now = to_local(utcnow())
    later = (local_now + timedelta(hours=5)).strftime("%H:%M")
    sooner = (local_now + timedelta(hours=2)).strftime("%H:%M")

    config = QuoteAutomation(enabled=True, slots=[later], platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    before = head.scheduled_time

    config.slots = normalise_slots([sooner, later])
    after = await _resave(session, schedule, config)

    assert after.id == head.id
    assert after.scheduled_time < before


async def test_adding_a_slot_that_already_passed_today_does_not_move_the_run(session):
    local_now = to_local(utcnow())
    later = (local_now + timedelta(hours=3)).strftime("%H:%M")
    already_gone = (local_now - timedelta(hours=2)).strftime("%H:%M")

    config = QuoteAutomation(enabled=True, slots=[later], platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    before = head.scheduled_time

    config.slots = normalise_slots([already_gone, later])
    after = await _resave(session, schedule, config)

    assert after.scheduled_time == before
    assert already_gone in after.recurrence


async def test_changing_frequency_moves_the_managed_series(session):
    config = QuoteAutomation(
        enabled=True, slots=["09:00"], platforms={"bluesky": {}}
    )
    schedule, head = await _start(session, config)
    assert head.recurrence == "@slots 09:00"

    config.frequency = "quarterly"
    config.quarter_day = "first"
    moved = await _resave(session, schedule, config)

    assert moved.id == head.id
    assert moved.recurrence == "@every quarter on first at 09:00"
    assert to_local(moved.scheduled_time).month in (1, 4, 7, 10)


async def test_a_sparse_schedule_still_gets_a_next_run(session):
    """A quarterly series' next run can be months away, which is past the
    scheduler's horizon -- the row still has to exist and carry a real time."""
    config = QuoteAutomation(
        enabled=True,
        frequency="nth",
        nth="last",
        nth_weekday="fri",
        slots=["17:00"],
        platforms={"bluesky": {}},
    )
    _schedule, head = await _start(session, config)

    assert head is not None
    assert head.scheduled_time > utcnow()
    assert to_local(head.scheduled_time).strftime("%a") == "Fri"


async def test_an_unusable_frequency_does_not_start_a_series(session):
    config = QuoteAutomation(
        enabled=True, frequency="weekly", weekdays=[], platforms={"bluesky": {}}
    )
    _schedule, head = await _start(session, config)
    assert head is None
    assert (await session.execute(select(ScheduledPost))).scalars().all() == []


async def test_a_long_schedule_survives_the_database_round_trip(session):
    """The recurrence column was String(100). Every day of the month with 24
    slots is about 250 characters, and MySQL in strict mode rejects an
    over-long value rather than truncating it, so this used to be a 500."""
    config = QuoteAutomation(
        enabled=True,
        frequency="monthly",
        month_days=[str(d) for d in range(1, 32)] + ["last"],
        slots=[f"{hour:02d}:00" for hour in range(24)],
        platforms={"bluesky": {}},
    )
    assert config.validate() == []
    assert len(config.recurrence) > 100

    _schedule, head = await _start(session, config)
    await session.rollback()
    await session.refresh(head)

    assert head.recurrence == config.recurrence


# --- surviving downtime ---


async def test_downtime_does_not_kill_the_managed_series(session):
    """The whole point of the managed series is that it keeps running. Before
    this, two hours of downtime across a slot ended it permanently while the
    saved configuration still said it was on."""
    from hub.posting.services.scheduler_service import SchedulerService

    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    head_id, schedule_id = head.id, schedule.id

    # The droplet was off when this slot came round.
    head.scheduled_time = utcnow() - timedelta(
        hours=settings.misfire_grace_hours + 4
    )
    await session.commit()

    await SchedulerService().rehydrate()
    await session.rollback()

    revived = await _head(session, schedule_id)
    assert revived is not None, "the schedule died on a restart"
    assert revived.id != head_id
    assert revived.options["automation"] is True
    assert revived.scheduled_time > utcnow()
    schedule = await session.get(QuoteSchedule, schedule_id, populate_existing=True)
    assert schedule.posts_sent == 0, "a skipped run is not a post"


async def test_reconcile_recreates_a_lost_managed_head(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    schedule_id = schedule.id

    # However it happened -- a cancel, a skip, a hand-edit -- the series is
    # gone while the schedule still says it is on.
    head.status = "cancelled"
    head.recurrence = None
    await session.commit()
    assert await _head(session, schedule_id) is None

    await automation_service.reconcile()
    await session.rollback()

    assert await _head(session, schedule_id) is not None


async def test_reconcile_leaves_a_healthy_series_alone(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    schedule_id, head_id, when = schedule.id, head.id, head.scheduled_time

    await automation_service.reconcile()
    await session.rollback()

    live = await _head(session, schedule_id)
    assert live.id == head_id
    assert live.scheduled_time == when


async def test_reconcile_does_not_resurrect_a_disabled_schedule(session):
    schedule = await automation_service.save(session, QuoteAutomation(enabled=False))
    schedule_id = schedule.id

    await automation_service.reconcile()
    await session.rollback()

    assert await _head(session, schedule_id) is None


async def test_disabling_cancels_the_head(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, head = await _start(session, config)
    head_id = head.id

    config.enabled = False
    assert await _resave(session, schedule, config) is None

    cancelled = await session.get(ScheduledPost, head_id)
    await session.refresh(cancelled)
    assert cancelled.status == "cancelled"
    # Cleared so the row cannot be mistaken for a live series later.
    assert cancelled.recurrence is None


async def test_re_enabling_starts_a_fresh_head(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, first = await _start(session, config)
    first_id = first.id

    config.enabled = False
    await _resave(session, schedule, config)

    config.enabled = True
    second = await _resave(session, schedule, config)

    assert second is not None
    assert second.id != first_id
    assert second.status == "pending"


async def test_applying_while_disabled_creates_nothing(session):
    _schedule, head = await _start(session, QuoteAutomation())
    assert head is None
    rows = (await session.execute(select(ScheduledPost))).scalars().all()
    assert rows == []


async def test_hand_made_recurring_posts_are_left_alone(session):
    """A schedule must never touch a series made on Compose."""
    manual = ScheduledPost(
        source="manual",
        content_type="custom_text",
        custom_text="Mine",
        custom_headline="Mine",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        recurrence="0 7 * * *",
        status="pending",
        cooldown_days=180,
    )
    session.add(manual)
    await session.commit()
    await session.refresh(manual)

    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, _head_row = await _start(session, config)
    config.enabled = False
    await _resave(session, schedule, config)

    await session.refresh(manual)
    assert manual.status == "pending"
    assert manual.recurrence == "0 7 * * *"


async def test_a_duplicate_head_is_cleaned_up(session):
    """Belt and braces: if a crash ever left two heads, the newest wins."""
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule, first = await _start(session, config)

    stray = ScheduledPost(
        source="recurring_quote",
        content_type="quote_image",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        recurrence=config.recurrence,
        status="pending",
        cooldown_days=180,
        options={"automation": True},
        schedule_id=schedule.id,
    )
    session.add(stray)
    await session.commit()
    await session.refresh(stray)

    head = await _head(session, schedule.id)
    assert head.id == stray.id  # newest wins

    await session.refresh(first)
    assert first.status == "cancelled"


async def test_a_configuration_saved_with_landscape_still_loads(session):
    """Landscape was dropped when the card presets became Instagram-only.
    A config saved before that is not the operator's mistake, so the loader
    moves it to square rather than leaving the page in a validation error
    they have no control over."""
    from hub.posting.models import AppSetting
    from hub.posting.services.settings_service import QUOTE_AUTOMATION_KEY

    session.add(
        AppSetting(
            key=QUOTE_AUTOMATION_KEY,
            value={
                "enabled": True,
                "image_preset": "landscape",
                "platforms": {"bluesky": {}},
            },
        )
    )
    await session.commit()

    loaded = await get_quote_automation(session)
    assert loaded.image_preset == "square"
    assert loaded.validate() == []


def test_a_card_shape_typed_into_the_form_is_still_rejected():
    """Healing on load must not turn into accepting anything at all."""
    assert QuoteAutomation(image_preset="hexagon").validate()


# --- the schedule has to fit the column it is stored in ---


def test_the_busiest_legal_schedule_fits_the_column():
    """MAX_SLOTS said 24 while scheduled_posts.recurrence held 100 characters.

    Saving a 16-slot schedule raised a DataError the route did not catch, so
    the operator got a 500 -- after the settings blob had already been
    committed, leaving the Automation page showing a schedule the scheduler
    was not running.
    """
    config = QuoteAutomation(
        frequency="daily", slots=[f"{hour:02d}:00" for hour in range(MAX_SLOTS)]
    )
    assert config.validate() == []
    assert len(config.recurrence) <= MAX_RECURRENCE_LENGTH


def test_the_longest_possible_pattern_fits_the_column():
    """Every day of the month plus the last, at every slot: the worst case."""
    config = QuoteAutomation(
        frequency="monthly",
        month_days=[str(d) for d in range(1, 32)] + ["last"],
        slots=[f"{hour:02d}:{minute:02d}" for hour in range(12) for minute in (0, 30)],
    )
    assert config.validate() == []
    assert len(config.recurrence) <= MAX_RECURRENCE_LENGTH


def test_a_recurrence_too_long_to_store_is_rejected_not_truncated():
    """Compose takes a hand-typed expression, which nothing else bounds."""
    assert not is_valid_recurrence("@slots " + ",".join(["09:00"] * 200))


async def test_a_full_day_of_slots_round_trips_through_the_database(session):
    config = QuoteAutomation(
        enabled=True,
        frequency="daily",
        slots=[f"{hour:02d}:00" for hour in range(MAX_SLOTS)],
        platforms={"bluesky": {}},
        content_type="quote",
    )
    _schedule, head = await _start(session, config)

    assert head is not None
    await session.rollback()
    await session.refresh(head)
    assert head.recurrence == config.recurrence
    assert head.recurrence.count(",") + 1 == MAX_SLOTS
