"""Quote automation: slot recurrences, configuration, and the managed series."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import ScheduledPost
from app.timeutils import to_local, to_utc, utcnow
from services import automation_service
from services.scheduler_service import (
    describe_recurrence,
    format_slots,
    is_valid_recurrence,
    next_occurrence,
    parse_slots,
    preview_occurrences,
)
from services.settings_service import (
    DEFAULT_SLOTS,
    QuoteAutomation,
    get_quote_automation,
    normalise_slots,
    save_quote_automation,
)

# --- slot recurrence format ---


def test_format_and_parse_round_trip():
    expression = format_slots(["09:00", "12:30"])
    assert expression == "@slots 09:00,12:30"
    assert parse_slots(expression) == [(9, 0), (12, 30)]


def test_slots_are_sorted_and_deduplicated_on_parse():
    assert parse_slots("@slots 18:00,09:00,18:00,12:30") == [(9, 0), (12, 30), (18, 0)]


def test_a_cron_expression_is_not_a_slot_list():
    """parse_slots returning None is how the two recurrence kinds are told
    apart, so a cron must not accidentally parse as slots."""
    assert parse_slots("0 9 * * *") is None
    assert parse_slots(None) is None
    assert parse_slots("") is None


@pytest.mark.parametrize(
    "bad", ["@slots 25:00", "@slots 09:99", "@slots nonsense", "@slots ", "@slots :"]
)
def test_malformed_slot_lists_are_rejected(bad):
    assert parse_slots(bad) is None
    assert not is_valid_recurrence(bad)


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
    times = [to_local(t).strftime("%H:%M") for t in preview_occurrences("@slots 09:00,12:30", 4)]
    assert times == ["09:00", "12:30", "09:00", "12:30"]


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


async def test_configuration_round_trips(session):
    config = QuoteAutomation(
        enabled=True,
        slots=["06:30", "21:45"],
        cooldown_days=45,
        content_type="quote",
        image_preset="portrait",
        platforms={"bluesky": {}, "reddit": {"subreddit": "quotes"}},
        author_id=7,
    )
    await save_quote_automation(session, config)

    loaded = await get_quote_automation(session)
    assert loaded == config


async def test_missing_configuration_falls_back_to_defaults(session):
    assert await get_quote_automation(session) == QuoteAutomation()


async def test_an_unknown_stored_field_is_ignored(session):
    """Adding a field later must not break a database written by an older
    version, and neither must removing one."""
    from app.models import AppSetting
    from services.settings_service import QUOTE_AUTOMATION_KEY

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
    head = await automation_service.apply(session, config)

    assert head is not None
    assert head.status == "pending"
    assert head.source == "recurring_quote"
    assert head.recurrence == config.recurrence
    assert head.options["automation"] is True
    assert head.scheduled_time > utcnow()


async def test_applying_twice_does_not_duplicate_the_series(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    first = await automation_service.apply(session, config)
    second = await automation_service.apply(session, config)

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


async def test_resaving_unrelated_settings_does_not_move_the_next_run(session):
    """Changing the cooldown should not push the next post back."""
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    head = await automation_service.apply(session, config)
    original_time = head.scheduled_time

    config.cooldown_days = 30
    again = await automation_service.apply(session, config)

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
    head = await automation_service.apply(session, config)
    before = head.scheduled_time

    config.slots = normalise_slots([sooner, later])
    after = await automation_service.apply(session, config)

    assert after.id == head.id
    assert after.scheduled_time < before


async def test_adding_a_slot_that_already_passed_today_does_not_move_the_run(session):
    local_now = to_local(utcnow())
    later = (local_now + timedelta(hours=3)).strftime("%H:%M")
    already_gone = (local_now - timedelta(hours=2)).strftime("%H:%M")

    config = QuoteAutomation(enabled=True, slots=[later], platforms={"bluesky": {}})
    head = await automation_service.apply(session, config)
    before = head.scheduled_time

    config.slots = normalise_slots([already_gone, later])
    after = await automation_service.apply(session, config)

    assert after.scheduled_time == before
    assert already_gone in after.recurrence


async def test_disabling_cancels_the_head(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    head = await automation_service.apply(session, config)
    head_id = head.id

    config.enabled = False
    assert await automation_service.apply(session, config) is None

    cancelled = await session.get(ScheduledPost, head_id)
    await session.refresh(cancelled)
    assert cancelled.status == "cancelled"
    # Cleared so the row cannot be mistaken for a live series later.
    assert cancelled.recurrence is None


async def test_re_enabling_starts_a_fresh_head(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    first = await automation_service.apply(session, config)
    first_id = first.id

    config.enabled = False
    await automation_service.apply(session, config)

    config.enabled = True
    second = await automation_service.apply(session, config)

    assert second is not None
    assert second.id != first_id
    assert second.status == "pending"


async def test_applying_while_disabled_creates_nothing(session):
    assert await automation_service.apply(session, QuoteAutomation()) is None
    rows = (await session.execute(select(ScheduledPost))).scalars().all()
    assert rows == []


async def test_hand_made_recurring_posts_are_left_alone(session):
    """The managed schedule must never touch a series made on Compose."""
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

    await automation_service.apply(
        session, QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    )
    await automation_service.apply(session, QuoteAutomation(enabled=False))

    await session.refresh(manual)
    assert manual.status == "pending"
    assert manual.recurrence == "0 7 * * *"


async def test_find_managed_series_ignores_manual_ones(session):
    manual = ScheduledPost(
        source="recurring_quote",  # same source, but no automation flag
        content_type="quote",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        recurrence="0 7 * * *",
        status="pending",
        cooldown_days=180,
        options={"image_preset": "square"},
    )
    session.add(manual)
    await session.commit()

    assert await automation_service.find_managed_series(session) is None


async def test_a_duplicate_head_is_cleaned_up(session):
    """Belt and braces: if a crash ever left two heads, the newest wins."""
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    first = await automation_service.apply(session, config)

    stray = ScheduledPost(
        source="recurring_quote",
        content_type="quote_image",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        recurrence=config.recurrence,
        status="pending",
        cooldown_days=180,
        options={"automation": True},
    )
    session.add(stray)
    await session.commit()
    await session.refresh(stray)

    head = await automation_service.find_managed_series(session)
    assert head.id == stray.id  # newest wins

    await session.refresh(first)
    assert first.status == "cancelled"
