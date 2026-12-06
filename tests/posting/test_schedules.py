"""Several quote schedules: whose quotes, how long, never too close, and the page."""

from __future__ import annotations

from datetime import date, timedelta
from itertools import pairwise

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.models import Author, Quote, QuoteSchedule, ScheduledPost
from hub.posting.services import (
    automation_service,
    calendar_service,
    quote_service,
    schedule_clash,
)
from hub.posting.services.quote_service import QuotePool
from hub.posting.services.settings_service import QuoteAutomation, automation_to_dict
from hub.posting.timeutils import local_day_start, to_local, utcnow

#: A Tuesday morning, local. The pure tests count every run from it and never
#: read the clock, so it does not matter whether it is past.
PINNED = local_day_start(date(2031, 3, 4)) + timedelta(hours=6)


def _schedule(automation: QuoteAutomation, **fields) -> QuoteSchedule:
    """An unsaved schedule, for the pure functions."""
    values = {"id": None, "name": "S", "enabled": automation.enabled,
              "config": automation_to_dict(automation), "posts_sent": 0, "started_at": PINNED}
    values.update(fields)
    return QuoteSchedule(**values)


async def _author(session, name, quotes, field=None, posted_days_ago=None):
    author = Author(name=name, field=field)
    session.add(author)
    await session.flush()
    for i in range(quotes):
        last = utcnow() - timedelta(days=posted_days_ago[i]) if posted_days_ago and i < len(posted_days_ago) else None
        session.add(Quote(text=f"{name} says number {i}.", author_id=author.id, status="active",
                          last_posted=last, times_posted=1 if last else 0))
    await session.commit()
    return author.id


# --- Equal turns ------------------------------------------------------------------


async def test_each_author_takes_a_turn_however_many_quotes_they_have(session):
    many = await _author(session, "Prolific", 12, posted_days_ago=[400, 400, 400])
    few = await _author(session, "Sparing", 2, posted_days_ago=[2])
    pool = QuotePool(author_ids=(many, few))

    # Sparing was posted two days ago, Prolific a year ago: Prolific's turn,
    # though the cooldown keeps only Sparing's second quote out.
    first = await quote_service.select_quote(session, cooldown_days=1, pool=pool, rotation="authors")
    assert first.author_id == many

    # Prolific just went out; now it is Sparing's turn, not another Prolific.
    first.last_posted = utcnow()
    await session.commit()
    second = await quote_service.select_quote(session, cooldown_days=1, pool=pool, rotation="authors")
    assert second.author_id == few


async def test_an_author_with_nothing_available_is_passed_over(session):
    done = await _author(session, "Used up", 1, posted_days_ago=[1])
    ready = await _author(session, "Ready", 1, posted_days_ago=[300])
    quote = await quote_service.select_quote(
        session, cooldown_days=30, pool=QuotePool(author_ids=(done, ready)), rotation="authors"
    )
    assert quote.author_id == ready


async def test_a_preview_alternates_authors_without_posting_anything(session):
    a = await _author(session, "Alpha", 5)
    b = await _author(session, "Beta", 5)
    recent: list[int] = []
    chosen: set[int] = set()
    picked = []
    for _ in range(4):
        q = await quote_service.select_quote(
            session, pool=QuotePool(author_ids=(a, b)), rotation="authors",
            recent_authors=recent, exclude_ids=chosen,
        )
        picked.append(q.author_id)
        chosen.add(q.id)
        if q.author_id in recent:
            recent.remove(q.author_id)
        recent.append(q.author_id)
    assert set(picked) == {a, b}
    assert all(x != y for x, y in pairwise(picked)), picked


async def test_a_field_draws_in_every_author_in_it(session):
    stoic = await _author(session, "Seneca", 2, field="Philosophy")
    await _author(session, "Poet", 2, field="Poetry")
    named = await _author(session, "Named", 2)
    pool = QuotePool(author_ids=(named,), author_fields=("Philosophy",))
    status = await quote_service.pool_status(session, pool=pool)
    assert (status.total_active, status.authors) == (4, 2)
    seen = set()
    for _ in range(10):
        q = await quote_service.select_quote(session, pool=pool, rotation="pool")
        seen.add(q.author_id)
    assert seen <= {stoic, named}


# --- How long it runs -------------------------------------------------------------


def test_nothing_goes_out_before_the_start_day():
    starts = to_local(PINNED).date() + timedelta(days=10)
    config = QuoteAutomation(enabled=True, slots=["09:00"], starts_on=starts.isoformat())
    first = automation_service.next_run(_schedule(config), config, after=PINNED)
    assert to_local(first).date() == starts and to_local(first).strftime("%H:%M") == "09:00"


def test_an_end_date_is_the_last_day_it_posts():
    last_day = to_local(PINNED).date() + timedelta(days=2)
    config = QuoteAutomation(enabled=True, slots=["09:00", "21:00"], end_kind="date", end_date=last_day.isoformat())
    schedule = _schedule(config)
    runs, cursor = [], PINNED
    while (cursor := automation_service.next_run(schedule, config, after=cursor)) is not None:
        runs.append(to_local(cursor))
    assert len(runs) == 6 and runs[-1].date() == last_day and runs[-1].hour == 21


def test_weeks_count_from_when_it_was_turned_on():
    config = QuoteAutomation(enabled=True, slots=["09:00"], end_kind="weeks", end_weeks=1)
    schedule = _schedule(config, started_at=PINNED)
    runs, cursor = [], PINNED
    while (cursor := automation_service.next_run(schedule, config, after=cursor)) is not None:
        runs.append(cursor)
    assert len(runs) == 7
    assert runs[-1] < PINNED + timedelta(weeks=1)


async def test_it_turns_itself_off_after_its_number_of_posts(session):
    config = QuoteAutomation(enabled=True, slots=["09:00"], platforms={"bluesky": {}}, end_kind="posts", end_posts=2)
    schedule = await automation_service.save(session, config)
    head = await automation_service.apply(session, schedule)

    # A skipped run is not a post.
    assert await automation_service.continue_series(session, head, sent=False) is not None
    assert await automation_service.continue_series(session, head, sent=True) is not None
    assert await automation_service.continue_series(session, head, sent=True) is None

    await session.refresh(schedule)
    assert schedule.enabled is False and schedule.posts_sent == 2
    assert schedule.ended_at is not None and "2 posts" in schedule.end_note
    assert await automation_service.find_managed_series(session, schedule.id) is None


async def test_the_scheduler_stops_the_series_at_its_end(session):
    from hub.posting.services.scheduler_service import SchedulerService

    config = QuoteAutomation(enabled=True, slots=["09:00"], platforms={"bluesky": {}}, end_kind="posts", end_posts=1)
    schedule = await automation_service.save(session, config)
    head = await automation_service.apply(session, schedule)
    head.status = "posted"
    await session.commit()

    assert await SchedulerService().materialise_next(session, head, sent=True) is None
    await session.refresh(schedule)
    assert schedule.enabled is False
    pending = (await session.execute(select(ScheduledPost).where(ScheduledPost.status == "pending"))).scalars().all()
    assert pending == []


async def test_a_successor_keeps_its_schedule(session):
    from hub.posting.services.scheduler_service import SchedulerService

    schedule = await automation_service.save(session, QuoteAutomation(enabled=True, platforms={"bluesky": {}}))
    head = await automation_service.apply(session, schedule)
    head.status = "posted"
    await session.commit()
    successor = await SchedulerService().materialise_next(session, head, sent=True)
    assert successor.schedule_id == schedule.id
    await session.refresh(schedule)
    assert schedule.posts_sent == 1


async def test_an_end_that_passed_while_off_finishes_it_on_saving(session):
    yesterday = (to_local(utcnow()).date() - timedelta(days=1)).isoformat()
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}}, end_kind="date", end_date=yesterday)
    assert "The end date has already passed." in config.validate()
    schedule = await automation_service.save(session, config)
    assert await automation_service.apply(session, schedule) is None
    await session.refresh(schedule)
    assert schedule.enabled is False and "end date" in schedule.end_note


async def test_turning_it_on_again_starts_a_new_run(session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}}, end_kind="posts", end_posts=5)
    schedule = await automation_service.save(session, config)
    await automation_service.finish(session, schedule, "Finished after 5 posts.")
    schedule.posts_sent = 5
    await session.commit()

    config.enabled = True
    schedule = await automation_service.save(session, config, schedule=schedule)
    assert schedule.posts_sent == 0 and schedule.ended_at is None and schedule.end_note is None
    assert await automation_service.apply(session, schedule) is not None


def test_the_calendar_stops_projecting_at_the_end():
    last_day = to_local(PINNED).date() + timedelta(days=3)
    config = QuoteAutomation(enabled=True, slots=["09:00"], end_kind="date", end_date=last_day.isoformat())
    schedule = _schedule(config, id=1)
    head = ScheduledPost(id=5, recurrence=config.recurrence, status="pending",
                         scheduled_time=automation_service.next_run(schedule, config, after=PINNED), schedule_id=1)
    far = PINNED + timedelta(days=30)
    projected = calendar_service.projected_times(head, far, schedule)
    assert projected and max(to_local(t).date() for t in projected) == last_day
    assert len(calendar_service.projected_times(head, far)) > len(projected), "without it, it runs on"


# --- Never too close --------------------------------------------------------------


def _on(slots, platforms=("bluesky",), name="Other", id=2, **fields):
    config = QuoteAutomation(enabled=True, slots=slots, platforms={p: {} for p in platforms}, **fields)
    return _schedule(config, id=id, name=name), config


def test_two_schedules_too_close_on_a_shared_platform_clash():
    other, _ = _on(["09:15"], platforms=("bluesky", "mastodon"))
    mine, config = _on(["09:00"], platforms=("bluesky",), id=1)
    clash = schedule_clash.find_clash(mine, config, [other], now=PINNED)
    assert clash is not None and clash.platforms == ("Bluesky",) and "Other" in clash.message()


@pytest.mark.parametrize("theirs", [
    {"slots": ["10:00"]},  # far enough apart
    {"slots": ["09:00"], "platforms": ("mastodon",)},  # nothing shared
])
def test_schedules_apart_or_on_different_platforms_do_not(theirs):
    other, _ = _on(**theirs)
    mine, config = _on(["09:00"], id=1)
    assert schedule_clash.find_clash(mine, config, [other], now=PINNED) is None


def test_a_schedule_that_is_off_or_over_is_no_obstacle():
    off, _ = _on(["09:00"])
    off.enabled = False
    ended_day = to_local(PINNED).date() + timedelta(days=5)
    over, _ = _on(["09:00"], id=3, end_kind="date", end_date=ended_day.isoformat())
    mine, config = _on(["09:00"], id=1, starts_on=(ended_day + timedelta(days=1)).isoformat())
    assert schedule_clash.find_clash(mine, config, [off, over], now=PINNED) is None
    # The same times without the start day would clash with the one that is over.
    early, early_config = _on(["09:00"], id=1)
    assert schedule_clash.find_clash(early, early_config, [over], now=PINNED) is not None


def test_different_days_at_the_same_time_do_not_clash():
    other, _ = _on(["09:00"], frequency="weekly", weekdays=["mon"])
    mine, config = _on(["09:00"], id=1, frequency="weekly", weekdays=["tue"])
    assert schedule_clash.find_clash(mine, config, [other], now=PINNED) is None


# --- The pages ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_scheduler(monkeypatch):
    from hub.posting.services.scheduler_service import scheduler_service

    monkeypatch.setattr(scheduler_service, "register", lambda *a, **k: None)
    monkeypatch.setattr(scheduler_service, "unregister", lambda *a, **k: None)


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main, security

    async def noop():
        return None

    monkeypatch.setattr(main.scheduler_service, "start", noop)
    monkeypatch.setattr(main.scheduler_service, "stop", noop)
    monkeypatch.setattr(main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://testserver",
                           follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def _form(name, slot, platform="bluesky", **extra):
    return {"name": name, "enabled": "on", "frequency": "daily", "slots": slot, "platforms": platform,
            "content_type": "quote", "cooldown_days": "30", "end_kind": "never", **extra}


async def _schedules(session):
    await session.rollback()
    return list((await session.execute(select(QuoteSchedule).order_by(QuoteSchedule.id))).scalars())


async def test_schedules_are_made_listed_and_kept_apart(client, session):
    await _author(session, "Seneca", 3)
    first = await client.post("/automation/new", data=_form("Mornings", "08:00"))
    assert first.status_code == 303
    second = await client.post("/automation/new", data=_form("Evenings", "20:00"))
    assert second.status_code == 303

    too_close = await client.post("/automation/new", data=_form("Clashing", "08:10"))
    assert too_close.status_code == 400
    assert "Mornings" in too_close.text and "30 minutes" in too_close.text
    assert 'value="Clashing"' in too_close.text, "what was typed is kept"

    # Off, it may be saved: it only has to be apart once it is turned on.
    off = await client.post("/automation/new", data={**_form("Clashing", "08:10"), "enabled": ""})
    assert off.status_code == 303
    schedules = await _schedules(session)
    assert [s.name for s in schedules] == ["Mornings", "Evenings", "Clashing"]
    refused = await client.post(f"/automation/{schedules[2].id}/toggle")
    assert "was+not+turned+on" in refused.headers["location"]

    page = (await client.get("/automation")).text
    for name in ("Mornings", "Evenings", "Clashing"):
        assert name in page
    assert 'id="coming-up"' in page


async def test_duplicate_delete_and_toggle(client, session):
    await _author(session, "Seneca", 3)
    await client.post("/automation/new", data=_form("Original", "08:00"))
    (original,) = await _schedules(session)
    original_id = original.id

    copied = await client.post(f"/automation/{original_id}/duplicate")
    copy = (await _schedules(session))[-1]
    assert copy.name == "Copy of Original" and copy.enabled is False
    assert f"/automation/{copy.id}" in copied.headers["location"]

    await client.post(f"/automation/{original_id}/toggle")
    await session.rollback()
    assert (await session.get(QuoteSchedule, original_id, populate_existing=True)).enabled is False
    assert await automation_service.find_managed_series(session, original_id) is None
    await client.post(f"/automation/{original_id}/toggle")
    await session.rollback()
    head = await automation_service.find_managed_series(session, original_id)
    assert head is not None
    head_id = head.id

    await client.post(f"/automation/{original_id}/delete")
    assert [s.name for s in await _schedules(session)] == ["Copy of Original"]
    row = await session.get(ScheduledPost, head_id, populate_existing=True)
    assert row.status == "cancelled" and row.schedule_id is None


async def test_post_one_now_sends_one_without_counting_it(client, session):
    await _author(session, "Seneca", 3)
    await client.post("/automation/new", data=_form("Now", "08:00"))
    (schedule,) = await _schedules(session)
    schedule_id = schedule.id

    response = await client.post(f"/automation/{schedule_id}/post-now")
    assert "sent+to" in response.headers["location"], response.headers["location"]
    await session.rollback()
    posts = (await session.execute(
        select(ScheduledPost).where(ScheduledPost.schedule_id == schedule_id, ScheduledPost.recurrence.is_(None))
    )).scalars().all()
    assert len(posts) == 1 and posts[0].status == "posted" and posts[0].quote_id is not None
    assert not (posts[0].options or {}).get("automation")
    assert (await session.get(QuoteSchedule, schedule_id, populate_existing=True)).posts_sent == 0
    page = (await client.get(f"/automation/{schedule_id}")).text
    assert "Seneca says" in page, "it shows in the schedule's history"


async def test_the_preview_reports_a_clash_and_the_end(client, session):
    await _author(session, "Seneca", 5)
    await client.post("/automation/new", data=_form("Mornings", "08:00"))
    preview = (await client.post("/api/automation/preview", data={
        **_form("Trial", "08:05"), "end_kind": "posts", "end_posts": "3", "count": "6",
    })).json()
    assert "Mornings" in preview["clash"]
    assert len(preview["rows"]) == 3 and preview["ends"] is True
    assert preview["window"] == "for 3 posts (0 sent)"


async def test_a_finished_schedule_says_so_on_the_dashboard(client, session):
    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule = await automation_service.save(session, config, name="Spring series")
    await automation_service.finish(session, schedule, "Finished after 30 posts.")
    html = (await client.get("/")).text
    assert "Spring series" in html and "Finished after 30 posts." in html


async def test_a_schedule_running_low_warns(client, session):
    await _author(session, "Seneca", 2)
    config = QuoteAutomation(enabled=True, slots=[f"{h:02d}:00" for h in range(0, 24, 4)],
                             platforms={"bluesky": {}}, content_type="quote")
    schedule = await automation_service.save(session, config, name="Busy")
    await automation_service.apply(session, schedule)
    assert "Runs out of quotes" in (await client.get("/automation")).text


def test_the_author_list_reads_as_words():
    from hub.posting.routes.automation import _who

    names = {1: "Seneca", 2: "Epictetus"}
    assert _who(QuoteAutomation(), names) == "Every author"
    assert _who(QuoteAutomation(author_ids=[1, 2], author_fields=["Poetry"]), names) == (
        "Seneca, Epictetus, anyone in Poetry"
    )

