"""The month calendar: projected repeats, empty days, and moving by whole days.

The clock is pinned to March 2025 for everything that reads it -- the month
has the US spring-forward on the 9th, which is what a day move must survive.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from hub.posting.models import ScheduledPost
from hub.posting.services import calendar_service
from hub.posting.timeutils import to_local, to_utc, utcnow

NOW = datetime(2025, 3, 5, 17, 0)  # 12:00 in New York, naive UTC


def _post(**fields) -> ScheduledPost:
    values = {
        "id": 1,
        "content_type": "custom_text",
        "custom_text": "Hello",
        "platforms": {"bluesky": {}},
        "status": "pending",
        "options": None,
        "recurrence": None,
        "source": "manual",
        "external_ref": None,
        "posted_at": None,
    }
    values.update(fields)
    return ScheduledPost(**values)


def _local(y, m, d, hh=9, mm=0) -> datetime:
    return to_utc(datetime(y, m, d, hh, mm))


def test_a_series_is_projected_at_its_own_local_time_across_the_clock_change():
    head = _post(recurrence="@slots 09:00", scheduled_time=_local(2025, 3, 6))
    times = calendar_service.projected_times(head, _local(2025, 3, 12, 23))
    assert [to_local(t).date() for t in times] == [date(2025, 3, d) for d in range(7, 13)]
    assert {to_local(t).strftime("%H:%M") for t in times} == {"09:00"}


def test_only_a_pending_series_is_projected():
    for status in ("posted", "cancelled", "processing"):
        head = _post(recurrence="@slots 09:00", scheduled_time=_local(2025, 3, 6), status=status)
        assert calendar_service.projected_times(head, _local(2025, 3, 31)) == []


def test_the_month_shows_posts_on_their_local_day_and_flags_empty_days():
    # 23:30 in New York on the 10th is the 11th in UTC; it belongs to the 10th.
    late = _post(id=1, scheduled_time=_local(2025, 3, 10, 23, 30))
    series = _post(id=2, content_type="quote", custom_text=None,
                   recurrence="@slots 09:00", scheduled_time=_local(2025, 3, 20))
    sent_today = _post(id=3, status="posted", scheduled_time=_local(2025, 3, 5, 8),
                       posted_at=_local(2025, 3, 5, 8))

    month = calendar_service.build_month(
        date(2025, 3, 1), [late, series], [sent_today], now_utc=NOW
    )
    days = {d.day: d for week in month.weeks for d in week}

    assert [e.post_id for e in days[date(2025, 3, 10)].entries] == [1]
    assert days[date(2025, 3, 11)].entries == []
    assert days[date(2025, 3, 20)].entries[0].kind == "scheduled"
    assert days[date(2025, 3, 21)].entries[0].kind == "projected"

    gaps = [d.day for d in month.gaps]
    expected = [date(2025, 3, d) for d in (6, 7, 8, 9, *range(11, 20))]
    assert gaps == expected, "today is covered by what already went out; the series covers the 20th on"
    assert not days[date(2025, 3, 2)].is_gap, "a past day is not a gap: it is too late"


def test_the_mix_counts_planned_posts_from_today_with_repeats():
    series = _post(id=2, content_type="quote", custom_text=None, platforms={"bluesky": {}, "mastodon": {}},
                   recurrence="@slots 09:00", scheduled_time=_local(2025, 3, 30))
    old = _post(id=4, scheduled_time=_local(2025, 3, 1))  # pending but in the past
    month = calendar_service.build_month(date(2025, 3, 1), [series, old], [], now_utc=NOW)
    assert month.planned_by_type == {"quote": 2}, "the 30th and its repeat on the 31st"
    assert month.planned_by_platform == {"bluesky": 2, "mastodon": 2}


def test_the_quote_schedule_cannot_be_dragged_and_a_finished_post_is_not_draggable():
    head = _post(content_type="quote", custom_text=None, recurrence="@slots 09:00",
                 options={"automation": True}, scheduled_time=_local(2025, 3, 6))
    plain = _post(id=5, scheduled_time=_local(2025, 3, 6))
    done = _post(id=6, status="posted", scheduled_time=_local(2025, 3, 4), posted_at=_local(2025, 3, 4))
    entries = calendar_service.entries_between(
        [head, plain], [done], _local(2025, 3, 1, 0), _local(2025, 3, 8, 0)
    )
    draggable = {(e.post_id, e.kind): e.draggable for e in entries}
    assert draggable[(5, "scheduled")] is True
    assert draggable[(1, "scheduled")] is False
    assert draggable[(6, "finished")] is False
    assert all(not e.draggable for e in entries if e.kind == "projected")


def test_upcoming_gaps_look_two_weeks_ahead():
    soon = _post(scheduled_time=_local(2025, 3, 7))
    gaps = calendar_service.upcoming_gaps([soon], now_utc=NOW)
    assert len(gaps) == calendar_service.GAP_WINDOW_DAYS - 1
    assert date(2025, 3, 7) not in gaps and date(2025, 3, 5) in gaps


def test_moving_by_days_keeps_the_local_clock_time_across_spring_forward():
    before = _local(2025, 3, 8, 9)
    after = calendar_service.shift_local_days(before, 1)
    assert to_local(after).strftime("%Y-%m-%d %H:%M") == "2025-03-09 09:00"
    assert after - before == timedelta(hours=23), "a 24-hour move would land at 10:00"


def test_a_bad_month_falls_back_to_this_one():
    today = date(2025, 3, 5)
    assert calendar_service.parse_month("2025-13", today) == date(2025, 3, 1)
    assert calendar_service.parse_month("junk", today) == date(2025, 3, 1)
    assert calendar_service.parse_month("2024-11", today) == date(2024, 11, 1)


# --- Pages ---------------------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security
    from hub.posting.services.scheduler_service import scheduler_service

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(scheduler_service, "register", lambda *a: None)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def _store(session, **fields) -> int:
    values = {
        "content_type": "custom_text",
        "custom_text": "Calendar entry",
        "platforms": {"bluesky": {}},
        "scheduled_time": utcnow() + timedelta(days=2),
        "status": "pending",
    }
    values.update(fields)
    post = ScheduledPost(**values)
    session.add(post)
    await session.commit()
    return post.id


async def test_the_calendar_page_shows_posts_and_repeats(client, session):
    post_id = await _store(session)
    await _store(session, content_type="quote", custom_text=None, recurrence="@slots 09:00",
                 options={"automation": True}, scheduled_time=utcnow() + timedelta(hours=1))
    month = to_local(utcnow() + timedelta(days=2)).strftime("%Y-%m")

    html = (await client.get("/posts/calendar", params={"month": month})).text
    assert f'data-post="{post_id}"' in html and 'draggable="true"' in html
    assert "cal-projected" in html
    assert 'href="/automation"' in html, "a repeat of the quote schedule opens the Automation page"


async def test_the_calendar_offers_compose_at_a_day_and_compose_takes_it(client):
    tomorrow = to_local(utcnow() + timedelta(days=1)).date().isoformat()
    html = (await client.get("/posts/calendar")).text
    assert f"/compose?at={tomorrow}T09:00" in html

    compose = (await client.get("/compose", params={"at": f"{tomorrow}T09:00"})).text
    assert f'value="{tomorrow}T09:00"' in compose
    junk = (await client.get("/compose", params={"at": '"><script>'})).text
    assert "<script>" not in junk.split('id="scheduled_time"')[1][:80]


async def test_the_dashboard_warns_about_empty_days_ahead(client, session):
    html = (await client.get("/")).text
    assert "of the next 14 days have nothing going out" in html

    today = to_local(utcnow()).date()
    for day in range(15):
        # Noon of each local day: "now plus a bit" can cross midnight.
        noon = to_utc(datetime.combine(today + timedelta(days=day), datetime.min.time()) + timedelta(hours=12))
        await _store(session, scheduled_time=noon)
    html = (await client.get("/")).text
    assert "nothing going out" not in html


async def test_dropping_a_post_on_another_day_moves_it_by_whole_days(client, session):
    post_id = await _store(session, scheduled_time=utcnow() + timedelta(days=1))
    await session.rollback()
    before = (await session.get(ScheduledPost, post_id)).scheduled_time

    response = await client.post(
        "/api/posts/bulk", data={"action": "shift", "ids": post_id, "amount": "3", "unit": "days"}
    )
    assert response.json()["done"] == [post_id]
    await session.rollback()
    moved = (await session.get(ScheduledPost, post_id, populate_existing=True)).scheduled_time
    assert to_local(moved).strftime("%H:%M") == to_local(before).strftime("%H:%M")
    assert (to_local(moved).date() - to_local(before).date()).days == 3
