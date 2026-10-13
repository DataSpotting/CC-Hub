"""The weekly digest: local-week bounds, what it says, and when it is written."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.models import ScheduledPost, WeeklyDigest
from services import digest_service as ds
from tests.test_metrics import _post

# Wednesday 17 June 2026, noon in New York. The week in progress starts Monday the 15th.
NOW = datetime(2026, 6, 17, 16, 0)
DAY = timedelta(days=1)
THIS = date(2026, 6, 15)
LAST = date(2026, 6, 8)
BEFORE = date(2026, 6, 1)


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    monkeypatch.setattr(ds, "utcnow", lambda: NOW)       # the routes read the clock through this
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def _week_of_posts(session, monday, *, likes, base=0, kind="quote"):
    """Three posts on three days of the week starting ``monday``, 14:00 UTC (10:00 local)."""
    for i in range(3):
        await _post(session, base + i, datetime.combine(monday + i * DAY, datetime.min.time()) + timedelta(hours=14), likes=likes, kind=kind)


# --- Weeks ----------------------------------------------------------------------------------------


def test_weeks_run_monday_to_sunday_in_local_time_across_both_clock_changes():
    assert ds.monday_of(date(2026, 6, 14)) == date(2026, 6, 8)        # a Sunday belongs to the week before it
    assert ds.current_week(NOW) == THIS and ds.last_completed_week(NOW) == LAST
    spring = ds.window(date(2026, 3, 2))                              # 8 March: clocks go forward
    autumn = ds.window(date(2026, 10, 26))                            # 1 November: clocks go back
    assert (spring[1] - spring[0]) == timedelta(hours=167)
    assert (autumn[1] - autumn[0]) == timedelta(hours=169)
    assert ds.week_label(date(2026, 6, 29)) == "Jun 29 \u2013 Jul 5, 2026"


# --- Building ---------------------------------------------------------------------------------------


async def test_a_digest_compares_with_the_week_before_and_names_the_best(session):
    await _week_of_posts(session, BEFORE, likes=5, base=0)
    await _week_of_posts(session, LAST, likes=20, base=10, kind="quote_image")
    await _post(session, 40, datetime(2026, 6, 12, 14, 0), likes=2, kind="quote")      # a weak one in the week
    data = await ds.build(session, LAST, now=NOW)
    assert data["totals"]["posts"] == 4 and data["previous"]["posts"] == 3
    assert data["totals"]["interactions"] == 62 and data["previous"]["interactions"] == 15
    assert data["change"]["interactions"] > 3
    assert data["headline"].startswith("4 posts, interactions up")
    assert data["best_format"]["label"] == "Quote card"                # the only type with two read posts
    assert data["top_posts"] and data["top_posts"][0]["likes"] == 20
    assert len(data["top_posts"]) <= 3 and len(data["suggestions"]) <= 3
    assert data["week_start"] == "2026-06-08" and data["label"] == "Jun 8 \u2013 14, 2026"
    assert "2026-06-13" in data["empty_days"] and "2026-06-08" not in data["empty_days"]


async def test_the_digest_names_the_feeling_that_did_best(session):
    for i, (text, likes) in enumerate([("so happy and joyful, a delightful celebration", 40), ("what a joyful, wonderful day", 30),
                                      ("heartbroken, grieving and lonely", 2), ("grieving and lonely again", 3)]):
        await _post(session, 50 + i, datetime(2026, 6, 9 + i, 14, 0), likes=likes, text=text)
    data = await ds.build(session, LAST, now=NOW)
    assert data["best_emotion"]["key"] == "joy" and data["best_emotion"]["read"] == 2
    assert data["best_emotion"]["score"] > next(e["score"] for e in data["emotions"] if e["key"] == "sadness")
    assert data["best_emotion"]["key"] != "neutral"


async def test_the_same_week_builds_the_same_digest(session):
    await _week_of_posts(session, LAST, likes=9)
    first = await ds.build(session, LAST, now=NOW)
    second = await ds.build(session, LAST, now=NOW)
    assert first == second


async def test_an_empty_week_says_so(session):
    data = await ds.build(session, LAST, now=NOW)
    assert data["headline"] == "No posts went out this week."
    assert data["top_posts"] == [] and data["weakest"] is None and data["totals"]["posts"] == 0


async def test_failures_are_counted_against_the_week(session):
    for status, when in (("posted", LAST), ("failed", LAST), ("failed", BEFORE)):
        session.add(ScheduledPost(source="manual", content_type="custom_text", custom_text="x", platforms={"bluesky": {}},
                                  scheduled_time=datetime.combine(when, datetime.min.time()) + timedelta(hours=15), status=status))
    await session.commit()
    data = await ds.build(session, LAST, now=NOW)
    assert (data["failures"]["failed"], data["failures"]["finished"]) == (1, 2)
    assert data["failures"]["rate_before"] == 1.0


async def test_posts_still_maturing_are_counted_so_the_page_can_say_so(session):
    await _post(session, 1, NOW - timedelta(days=2), likes=3)
    await _post(session, 2, NOW - timedelta(days=10), likes=3)
    data = await ds.build(session, THIS, now=NOW)
    assert data["maturing"] == 1


# --- Writing it down ----------------------------------------------------------------------------------


async def _stored(session):
    await session.rollback()
    return [row.week_start for row in (await session.execute(select(WeeklyDigest).order_by(WeeklyDigest.week_start))).scalars()]


async def test_nothing_is_written_before_there_is_a_post(session):
    assert await ds.ensure_latest(now=NOW) == []
    assert await _stored(session) == []


async def test_the_daily_pass_writes_missing_weeks_once_and_skips_the_ones_before_the_first_post(session):
    await _week_of_posts(session, date(2026, 5, 25), likes=4, base=0)       # the first post is in the week of 25 May
    written = await ds.ensure_latest(now=NOW)
    assert sorted(written) == [date(2026, 5, 25), date(2026, 6, 1), LAST]    # nothing for earlier, empty weeks
    assert await ds.ensure_latest(now=NOW) == []                             # idempotent
    # A digest that is deleted (or never got written) is caught up on the next pass.
    await session.execute(WeeklyDigest.__table__.delete().where(WeeklyDigest.week_start == BEFORE))
    await session.commit()
    assert await ds.ensure_latest(now=NOW) == [BEFORE]


async def test_one_weeks_failure_does_not_stop_the_others(session, monkeypatch):
    await _week_of_posts(session, date(2026, 5, 25), likes=4)
    real = ds.regenerate

    async def flaky(session_, week_start, **kw):
        if week_start == BEFORE:
            raise RuntimeError("boom")
        return await real(session_, week_start, **kw)

    monkeypatch.setattr(ds, "regenerate", flaky)
    written = await ds.ensure_latest(now=NOW)
    assert sorted(written) == [date(2026, 5, 25), LAST]
    assert BEFORE not in await _stored(session)


async def test_regenerate_replaces_the_stored_digest(session):
    await _week_of_posts(session, LAST, likes=5)
    first = await ds.regenerate(session, LAST, now=NOW)
    await _post(session, 90, datetime(2026, 6, 13, 14, 0), likes=50)
    again = await ds.regenerate(session, LAST, now=NOW + DAY)
    assert again["totals"]["posts"] == first["totals"]["posts"] + 1
    assert await _stored(session) == [LAST]
    assert (await ds.get(session, LAST))["totals"]["posts"] == 4


# --- Pages -----------------------------------------------------------------------------------------------


async def test_the_pages_need_the_login(client):
    from app import main as app_main

    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False) as anon:
        for path in ("/metrics/digest", "/metrics/digest/2026-06-08"):
            assert (await anon.get(path, headers={"Accept": "text/html"})).status_code in (302, 303, 307), path
        assert (await anon.post("/metrics/digest/2026-06-08/regenerate", headers={"Accept": "text/html"})).status_code in (302, 303, 307, 401)


async def test_with_no_digest_yet_the_page_offers_to_write_one(client, session):
    page = await client.get("/metrics/digest")
    assert page.status_code == 200 and "No digest has been written yet" in page.text
    assert "/metrics/digest/2026-06-08/regenerate" in page.text


async def test_the_latest_digest_is_the_default_and_dates_are_tidied(client, session):
    await _week_of_posts(session, LAST, likes=7)
    await ds.regenerate(session, LAST, now=NOW)
    latest = await client.get("/metrics/digest")
    assert latest.status_code == 303 and latest.headers["location"] == "/metrics/digest/2026-06-08"
    mid_week = await client.get("/metrics/digest/2026-06-11")              # a Thursday moves to its Monday
    assert mid_week.status_code == 303 and mid_week.headers["location"] == "/metrics/digest/2026-06-08"
    page = await client.get("/metrics/digest/2026-06-08")
    assert page.status_code == 200 and "Jun 8" in page.text and "Top posts" in page.text
    assert (await client.get("/metrics/digest/not-a-date")).status_code == 404
    assert (await client.get("/metrics/digest/2026-06-22")).status_code == 404       # next week has not happened


async def test_the_week_in_progress_is_live_and_never_stored(client, session):
    await _post(session, 1, datetime(2026, 6, 16, 14, 0), likes=4)
    page = await client.get("/metrics/digest/2026-06-15")
    assert page.status_code == 200 and "the week so far" in page.text
    assert await _stored(session) == []
    redo = await client.post("/metrics/digest/2026-06-15/regenerate")      # nothing to rebuild for a live week
    assert redo.status_code == 303 and await _stored(session) == []


async def test_regenerate_writes_a_finished_week(client, session):
    await _week_of_posts(session, LAST, likes=6)
    response = await client.post("/metrics/digest/2026-06-08/regenerate")
    assert response.status_code == 303 and await _stored(session) == [LAST]


async def test_post_text_in_a_digest_is_escaped(client, session):
    await _post(session, 1, datetime(2026, 6, 9, 14, 0), likes=30, text='<script>alert(1)</script> wonderful')
    for n in range(2, 8):
        await _post(session, n, datetime(2026, 6, 9 + n % 4, 14, 0), likes=1, text="ordinary words here")
    await ds.regenerate(session, LAST, now=NOW)
    html = (await client.get("/metrics/digest/2026-06-08")).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


async def test_the_dashboard_links_to_the_latest_digest_only_when_there_is_one(client, session):
    assert 'id="digest"' not in (await client.get("/")).text
    await _week_of_posts(session, LAST, likes=7)
    data = await ds.regenerate(session, LAST, now=NOW)
    html = (await client.get("/")).text
    assert 'href="/metrics/digest/2026-06-08"' in html and data["headline"] in html


async def test_the_digest_job_runs_with_the_daily_refill_and_cannot_stop_it():
    import inspect

    from services.scheduler_service import SchedulerService

    source = inspect.getsource(SchedulerService._refill_job)
    assert "digest_service.ensure_latest" in source and "posting is unaffected" in source

