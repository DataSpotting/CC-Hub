"""What follows a send: retries keep their job, and a series never forks.

Every path that sends a post -- the scheduler, Compose's "post now", the Retry
button -- goes through ``SchedulerService.run_claimed``. These pin the bugs it
replaced: a retry left with no job (and skipped at the next refill), a series
that moved on while its head still had a retry to come, a series ended for
good by a crash, and two heads made by saving a schedule mid-send.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from hub.posting.models import ScheduledPost
from hub.posting.services import posting_service
from hub.posting.services.platforms.base import PlatformError, PostContent, PostResult
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.scheduler_service import SERIES_HANDED_ON, SchedulerService
from hub.posting.timeutils import utcnow


class Refusing(DryRunAdapter):
    """A platform answering 503 until told otherwise."""

    def __init__(self, name: str):
        super().__init__(None)
        self.name = self.display_name = name
        self.refusing = True

    async def post(self, content: PostContent, options=None) -> PostResult:
        if self.refusing:
            raise PlatformError(f"{self.name} is down", retryable=True, http_status=503)
        return await super().post(content, options)


@pytest.fixture
def bluesky(monkeypatch):
    adapter = Refusing("bluesky")

    async def fake(session, platform, *, force_dry_run=False):
        return adapter

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)
    return adapter


@pytest.fixture
def scheduler():
    return SchedulerService()


async def make_post(session, **kwargs) -> ScheduledPost:
    values = {
        "source": "manual",
        "content_type": "custom_text",
        "custom_text": "Every day.",
        "custom_headline": "Title",
        "platforms": {"bluesky": {}},
        "scheduled_time": utcnow(),
        "status": "pending",
        "cooldown_days": 180,
        "max_retries": 2,
    }
    values.update(kwargs)
    post = ScheduledPost(**values)
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def pending_count(session) -> int:
    await session.rollback()
    return (
        await session.execute(
            select(func.count()).select_from(ScheduledPost).where(ScheduledPost.status == "pending")
        )
    ).scalar_one()


async def run(session, scheduler, post_id):
    claimed = await scheduler.claim(session, post_id)
    assert claimed is not None
    return await scheduler.run_claimed(session, claimed)


async def test_a_retry_gets_its_job_back(session, scheduler, bluesky):
    post = await make_post(session)
    outcome = await run(session, scheduler, post.id)
    assert outcome.status == "pending" and outcome.retry_scheduled_for is not None
    assert scheduler.is_registered(post.id), "the retry had no job and would be skipped"


async def test_a_series_waits_for_its_heads_retry_then_moves_on_once(session, scheduler, bluesky):
    head_id = (await make_post(session, recurrence="@slots 09:00")).id
    await run(session, scheduler, head_id)
    assert await pending_count(session) == 1, "the series moved on while a retry was still to come"

    bluesky.refusing = False
    outcome = await run(session, scheduler, head_id)
    assert outcome.status == "posted"
    assert await pending_count(session) == 1  # the head is done; one successor

    # Whatever touches the finished head again cannot make a second one.
    head = await session.get(ScheduledPost, head_id)
    assert head.options[SERIES_HANDED_ON] is True
    assert await scheduler.materialise_next(session, head) is None
    assert await pending_count(session) == 1


async def test_the_successor_does_not_inherit_the_mark(session, scheduler, bluesky):
    bluesky.refusing = False
    head = await make_post(session, recurrence="@slots 09:00", options={"keep": 1})
    await run(session, scheduler, head.id)
    await session.rollback()
    successor = (
        await session.execute(select(ScheduledPost).where(ScheduledPost.status == "pending"))
    ).scalar_one()
    assert successor.options == {"keep": 1}


async def test_a_crash_mid_send_marks_the_post_failed_and_the_series_goes_on(
    session, scheduler, monkeypatch
):
    async def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(posting_service, "execute_post", boom)
    head = await make_post(session, recurrence="@slots 09:00")
    head_id = head.id

    assert await run(session, scheduler, head_id) is None
    await session.rollback()
    assert (await session.get(ScheduledPost, head_id)).status == "failed"
    assert await pending_count(session) == 1, "the series stopped for good"


async def test_saving_a_schedule_mid_send_leaves_one_head(session, scheduler, bluesky):
    """The page cannot see a 'processing' head, so saving made a new one; the
    send then made a second. The send now defers to the page's."""
    from hub.posting.services import automation_service
    from hub.posting.services.settings_service import QuoteAutomation

    bluesky.refusing = False
    config = QuoteAutomation(
        enabled=True, platforms={"bluesky": {}}, content_type="quote", slots=["09:00"]
    )
    schedule = await automation_service.save(session, config)
    head = await automation_service.apply(session, schedule)
    assert head is not None

    sending = await scheduler.claim(session, head.id)  # mid-send from here
    newer = await automation_service.apply(session, schedule)
    assert newer is not None and newer.id != head.id

    await scheduler.materialise_next(session, sending, sent=True)
    await session.rollback()
    heads = (
        await session.execute(
            select(ScheduledPost).where(
                ScheduledPost.schedule_id == schedule.id, ScheduledPost.status == "pending"
            )
        )
    ).scalars().all()
    assert [h.id for h in heads] == [newer.id]


# --- through the routes ---


@pytest_asyncio.fixture
async def logged_in(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("pw"))
    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post("/login", data={"password": "pw", "next": "/"})
        yield client


async def test_post_now_gives_a_retry_its_job(logged_in, session, bluesky):
    from hub.posting.services.scheduler_service import scheduler_service

    response = await logged_in.post(
        "/compose",
        data={"platforms": "bluesky", "content_type": "custom_text", "custom_text": "hi", "post_now": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    await session.rollback()
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    try:
        assert post.status == "pending"
        assert scheduler_service.is_registered(post.id)
    finally:
        scheduler_service.unregister(post.id)


async def test_retrying_a_finished_series_row_does_not_fork_the_series(
    logged_in, session, bluesky
):
    from hub.posting.services.scheduler_service import scheduler_service

    old_id = (await make_post(session, recurrence="@slots 09:00", status="failed")).id
    response = await logged_in.post(f"/api/posts/{old_id}/retry")
    try:
        assert response.status_code == 200
        await session.rollback()
        old = await session.get(ScheduledPost, old_id)
        assert old.options[SERIES_HANDED_ON] is True
        # Its own retry is pending; no successor was made, and none will be.
        assert await pending_count(session) == 1
    finally:
        scheduler_service.unregister(old_id)


async def test_a_post_mid_send_cannot_be_cancelled(logged_in, session):
    post_id = (await make_post(session, status="processing", scheduled_time=utcnow() - timedelta(minutes=1))).id
    response = await logged_in.post(f"/api/posts/{post_id}/cancel")
    assert response.status_code == 400
    assert "being sent" in response.json()["error"]
    await session.rollback()
    assert (await session.get(ScheduledPost, post_id)).status == "processing"


async def test_a_pending_post_is_still_cancelled(logged_in, session):
    post_id = (await make_post(session, scheduled_time=utcnow() + timedelta(hours=1))).id
    response = await logged_in.post(f"/api/posts/{post_id}/cancel")
    assert response.status_code == 200
    await session.rollback()
    assert (await session.get(ScheduledPost, post_id)).status == "cancelled"
