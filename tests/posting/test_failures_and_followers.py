"""Failed posts on Results, the dashboard's links, and the readings that stayed here when the
Analytics page moved to the metrics app (follower counts)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.models import AccountSnapshot, PostLog, ScheduledPost
from hub.posting.services import engagement_service as eng
from hub.posting.services.platforms import bluesky, facebook, instagram, mastodon, threads
from hub.posting.services.platforms.base import PlatformError

# A fixed Monday noon in New York (UTC-4): nothing here reads the real clock.
NOW = datetime(2026, 6, 15, 16, 0)
DAY = timedelta(days=1)

@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


class _Followers:
    def __init__(self, count=None, error=None):
        self.count, self.error = count, error

    async def fetch_followers(self):
        if self.error:
            raise self.error
        return self.count


class _Adapters:
    def __init__(self, by):
        self.by = by

    async def get(self, platform):
        return self.by.get(platform)


async def test_followers_are_stored_once_a_day_and_one_failure_stops_nobody(session):
    adapters = _Adapters({"bluesky": _Followers(error=PlatformError("down")), "mastodon": _Followers(count=77)})
    report = eng.RunReport()
    await eng.record_followers(session, adapters, report, now=NOW)
    await eng.record_followers(session, _Adapters({"mastodon": _Followers(count=80)}), eng.RunReport(), now=NOW + timedelta(hours=3))
    await session.rollback()
    rows = (await session.execute(select(AccountSnapshot))).scalars().all()
    assert [(r.platform, r.followers) for r in rows] == [("mastodon", 80)]    # same day replaced, not doubled
    assert "bluesky" in report.follower_errors and report.followers == {"mastodon": 77}


async def test_failures_page_lists_failed_and_partial_posts_with_what_each_platform_said(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    bad = ScheduledPost(source="manual", content_type="custom_text", custom_text="this one broke", platforms={"threads": {}}, scheduled_time=now - DAY, status="failed")
    skipped = ScheduledPost(source="manual", content_type="custom_text", custom_text="skipped one", platforms={"threads": {}}, scheduled_time=now - DAY, status="skipped")
    session.add_all([bad, skipped])
    await session.flush()
    session.add(PostLog(post_id=bad.id, platform="threads", status="rate_limited", http_status_code=429, error_message="slow down", attempt_number=1))
    await session.commit()
    page = (await client.get("/results/failures?days=30")).text
    assert "this one broke" in page and "slow down" in page and "skipped one" not in page
    assert f'data-retry="{bad.id}"' in page                          # it can be retried from the list
    assert "this one broke" not in (await client.get("/results/failures?days=30&platform=bluesky")).text


async def test_a_platform_that_succeeded_on_retry_is_not_listed_as_failed(client, session):
    now = datetime.now(UTC).replace(tzinfo=None)
    post = ScheduledPost(source="manual", content_type="custom_text", custom_text="eventually fine", platforms={"threads": {}}, scheduled_time=now - DAY, status="partial")
    session.add(post)
    await session.flush()
    session.add(PostLog(post_id=post.id, platform="threads", status="failed", error_message="blip", attempt_number=1))
    session.add(PostLog(post_id=post.id, platform="threads", status="success", attempt_number=2))
    session.add(PostLog(post_id=post.id, platform="bluesky", status="failed", error_message="still broken", attempt_number=1))
    await session.commit()
    page = (await client.get("/results/failures?days=30")).text
    assert "still broken" in page and "blip" not in page


async def test_failures_page_survives_hostile_query_values_and_needs_the_login(client):
    for q in ("days=%C2%B2", "days=inf", "days=99999999999", "platform=../../etc"):
        assert (await client.get(f"/results/failures?{q}")).status_code == 200, q
    async with AsyncClient(transport=client._transport, base_url="http://testserver") as anon:
        assert (await anon.get("/results/failures")).status_code in (302, 303, 401)


async def test_dashboard_and_results_link_to_the_failed_posts(client):
    html = (await client.get("/")).text
    for href in ('href="/results/failures?days=7"', 'href="/posts"', 'href="/quotes"', 'href="/results?period=7&amp;sort=newest"'):
        assert href in html, href
    assert 'href="/results/failures"' in (await client.get("/results")).text


async def test_the_analytics_page_is_gone(client):
    for path in ("/metrics", "/metrics/top", "/metrics/digest", "/api/metrics/dashboard"):
        assert (await client.get(path)).status_code == 404, path
    assert ">Analytics<" not in (await client.get("/")).text


def test_every_adapter_that_reads_numbers_can_say_followers():
    from hub.posting.services.platforms import registry
    from hub.posting.services.platforms.base import PlatformAdapter

    for name, cls in registry.ADAPTERS.items():
        if getattr(cls, "supports_metrics", False):
            assert "fetch_followers" in cls.__dict__ or cls.fetch_followers is PlatformAdapter.fetch_followers, name



# --- Each adapter's follower count, against a fake of its API -------------------------------------


def _mock(monkeypatch, module, name, handler):
    monkeypatch.setattr(module, name, lambda *a, **k: httpx.AsyncClient(base_url="https://fake.test", transport=httpx.MockTransport(handler)))


async def test_each_adapter_reads_its_follower_count(monkeypatch):
    _mock(monkeypatch, bluesky, "build_appview_client",
          lambda r: httpx.Response(200, json={"followersCount": 1200}) if r.url.path.endswith("getProfile") and r.url.params["actor"] == "me.bsky.social" else httpx.Response(404))
    assert await bluesky.BlueskyAdapter({"handle": "@me.bsky.social", "app_password": "x"}).fetch_followers() == 1200

    _mock(monkeypatch, mastodon, "build_client",
          lambda r: httpx.Response(200, json={"followers_count": 310}) if r.url.path.endswith("verify_credentials") else httpx.Response(404))
    assert await mastodon.MastodonAdapter({"instance_url": "https://m.test", "access_token": "t"}).fetch_followers() == 310

    _mock(monkeypatch, facebook, "build_client",
          lambda r: httpx.Response(200, json={"followers_count": 905}) if r.url.path == "/111" else httpx.Response(404))
    assert await facebook.FacebookAdapter({"page_id": "111", "page_access_token": "t"}).fetch_followers() == 905

    _mock(monkeypatch, instagram, "build_client",
          lambda r: httpx.Response(200, json={"followers_count": 77}) if r.url.path == "/9" else httpx.Response(404))
    assert await instagram.InstagramAdapter({"ig_user_id": "9", "access_token": "EAAtoken"}).fetch_followers() == 77

    _mock(monkeypatch, threads, "build_client",
          lambda r: httpx.Response(200, json={"data": [{"name": "followers_count", "total_value": {"value": 2040}}]}) if r.url.path.endswith("threads_insights") else httpx.Response(404))
    assert await threads.ThreadsAdapter({"access_token": "tok"}).fetch_followers() == 2040


async def test_a_refused_follower_read_is_a_platform_error_not_a_crash(monkeypatch):
    import pytest

    _mock(monkeypatch, mastodon, "build_client", lambda r: httpx.Response(401, json={"error": "bad token"}))
    with pytest.raises(PlatformError):
        await mastodon.MastodonAdapter({"instance_url": "https://m.test", "access_token": "t"}).fetch_followers()


# --- Formats and leaderboards ----------------------------------------------------------------------
