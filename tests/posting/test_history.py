"""The accounts' full history: every old post listed, added once, and read once, a batch at a time."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from hub.posting.models import EngagementSnapshot, PublishedPost
from hub.posting.services import engagement_service as eng
from hub.posting.services import history_service as hist
from hub.posting.services.platforms.base import PlatformError, RemotePost
from hub.posting.timeutils import utcnow
from tests.posting.test_engagement import FakeAdapter, client  # noqa: F401  (client is a fixture)

DAY = timedelta(days=1)


class HistoryFake(FakeAdapter):
    def __init__(self):
        super().__init__()
        self.pages_asked: list[int] = []

    async def list_recent(self, since, max_pages=5):
        self.pages_asked.append(max_pages)
        return [p for p in self.listing if p.posted_at is None or p.posted_at >= since]


@pytest.fixture
def fake(monkeypatch):
    adapter = HistoryFake()

    async def get(self, platform):
        return adapter if platform == "bluesky" else None

    monkeypatch.setattr(eng._Adapters, "get", get)
    monkeypatch.setattr(hist, "PAUSE", 0)
    return adapter


async def _all(session):
    await session.rollback()
    return {r.external_id: r for r in (await session.execute(select(PublishedPost))).scalars()}


async def _readings(session):
    await session.rollback()
    return list((await session.execute(select(EngagementSnapshot))).scalars())


async def test_a_history_load_reaches_back_to_the_first_post_adds_each_once_and_reads_old_ones_as_30_day(session, fake):
    now = utcnow()
    fake.listing = [RemotePost(f"at://old{n}", now - (400 + n) * DAY, f"old post {n}") for n in range(5)]
    fake.listing.append(RemotePost("at://recent", now - 3 * DAY, "recent"))
    status = await hist.load(now=now)
    assert fake.pages_asked == [hist.HISTORY_MAX_PAGES], "the history listing pages far past the daily five"
    assert status["bluesky"]["listed"] == 6 and status["bluesky"]["added"] == 6
    rows = await _all(session)
    assert all(r.origin == "manual" for r in rows.values())
    readings = await _readings(session)
    assert len(readings) == 5 and {r.checkpoint for r in readings} == {30}, "an old post reads as its 30-day number"
    status = await hist.load(now=now)
    assert status["bluesky"]["added"] == 0 and len(await _all(session)) == 6, "run again, nothing added twice"
    assert len(await _readings(session)) == 5, "and nothing read twice"
    await session.rollback()
    assert await hist.pending(session, now) == {}


async def test_old_posts_are_read_a_batch_a_run_and_a_failing_platform_waits(session, fake, monkeypatch):
    now = utcnow()
    for n in range(6):
        session.add(PublishedPost(platform="bluesky", external_id=f"at://p{n}", origin="manual", status="live",
                                  posted_at=now - (200 + n) * DAY, text_sent="x"))
    await session.commit()
    adapters = eng._Adapters(session)
    report = eng.RunReport()
    assert await hist.read_old(session, adapters, report, now=now, limit=2) == 2
    await session.rollback()
    assert await hist.pending(session, now) == {"bluesky": 4}
    for n in range(6):
        fake.refuse[f"at://p{n}"] = "rate limited"
    report = eng.RunReport()
    tried = await hist.read_old(session, adapters, report, now=now, limit=10)
    assert tried == hist.GIVE_UP_AFTER, "three failures in a row and the platform is left for the next run"


async def test_the_daily_pass_carries_on_reading_old_posts(session, fake):
    now = utcnow()
    session.add(PublishedPost(platform="bluesky", external_id="at://ancient", origin="manual", status="live",
                              posted_at=now - 900 * DAY, text_sent="x"))
    await session.commit()
    report, _ = await eng.daily(now=now)
    assert report.taken == 1
    (reading,) = await _readings(session)
    assert reading.checkpoint == 30


async def test_one_platform_that_cannot_list_does_not_stop_the_load(session, fake, monkeypatch):
    async def broken(since, max_pages=5):
        raise PlatformError("token expired")

    monkeypatch.setattr(fake, "list_recent", broken)
    status = await hist.load(now=utcnow())
    assert status["bluesky"]["error"] == "token expired"


async def test_the_results_page_offers_the_history_load(client):  # noqa: F811
    page = (await client.get("/results")).text
    assert "Load full history" in page and 'action="/results/history"' in page
