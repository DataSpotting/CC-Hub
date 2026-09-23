"""Posting fan-out, partial failures and retries."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import PostLog, Quote, ScheduledPost
from app.timeutils import utcnow
from services import posting_service
from services.platforms.base import PlatformError, PostContent, PostResult
from services.platforms.dryrun import DryRunAdapter


class FailingAdapter(DryRunAdapter):
    """Stands in for a platform that is refusing posts."""

    def __init__(self, name: str, *, retryable: bool = True, rate_limited: bool = False):
        super().__init__(None)
        self.name = name
        self.display_name = name
        self._retryable = retryable
        self._rate_limited = rate_limited

    async def post(self, content: PostContent, options=None) -> PostResult:
        raise PlatformError(
            f"{self.name} is refusing posts",
            retryable=self._retryable,
            rate_limited=self._rate_limited,
            http_status=503,
        )


@pytest.fixture
def patch_adapters(monkeypatch):
    """Swap specific platforms for a failing adapter."""

    def apply(failing: dict[str, FailingAdapter]):
        real = posting_service.registry.get_adapter

        async def fake(session, platform, *, force_dry_run=False):
            if platform in failing:
                return failing[platform]
            return await real(session, platform, force_dry_run=force_dry_run)

        monkeypatch.setattr(posting_service.registry, "get_adapter", fake)

    return apply


async def make_post(session, **kwargs) -> ScheduledPost:
    defaults = {
        "source": "manual",
        "content_type": "custom_text",
        "custom_text": "A test post.",
        "custom_headline": "A title",
        "platforms": {"bluesky": {}, "reddit": {"subreddit": "test"}},
        "scheduled_time": utcnow(),
        "status": "processing",
        "cooldown_days": 180,
        "max_retries": 2,
    }
    defaults.update(kwargs)
    post = ScheduledPost(**defaults)
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


# --- platforms normalisation ---


def test_platforms_accepts_a_bare_list():
    assert posting_service.normalise_platforms(["bluesky", "reddit"]) == {
        "bluesky": {},
        "reddit": {},
    }


def test_platforms_accepts_the_options_mapping():
    raw = {"reddit": {"subreddit": "quotes"}}
    assert posting_service.normalise_platforms(raw) == raw


def test_platforms_accepts_a_json_string():
    assert posting_service.normalise_platforms('["bluesky"]') == {"bluesky": {}}


@pytest.mark.parametrize("value", [None, "", [], {}, "not json", 42])
def test_platforms_degrades_to_empty_rather_than_raising(value):
    assert posting_service.normalise_platforms(value) == {}


# --- fan-out ---


async def test_all_platforms_succeed(session):
    post = await make_post(session)
    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted"
    assert set(outcome.succeeded) == {"bluesky", "reddit"}
    assert post.posted_at is not None

    logs = (
        await session.execute(select(PostLog).where(PostLog.post_id == post.id))
    ).scalars().all()
    assert len(logs) == 2
    assert all(entry.status == "success" for entry in logs)


async def test_no_platforms_selected_fails_cleanly(session):
    post = await make_post(session, platforms={})
    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "failed"
    assert "no platforms" in (outcome.message or "").lower()


async def test_partial_failure_is_recorded_as_partial(session, patch_adapters):
    """The case the spec's version could not express.

    It set status='posted' at the end regardless of what happened, so a post
    that reached one platform and failed on another looked like a clean send.
    """
    patch_adapters({"reddit": FailingAdapter("reddit", retryable=False)})
    post = await make_post(session, max_retries=0)

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "partial"
    assert outcome.succeeded == ["bluesky"]
    assert outcome.failed == ["reddit"]
    assert "reddit" in post.error_message


async def test_total_failure_is_recorded_as_failed(session, patch_adapters):
    patch_adapters(
        {
            "reddit": FailingAdapter("reddit", retryable=False),
            "bluesky": FailingAdapter("bluesky", retryable=False),
        }
    )
    post = await make_post(session, max_retries=0)

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "failed"
    assert outcome.succeeded == []


async def test_retryable_failure_reschedules_instead_of_failing(session, patch_adapters):
    patch_adapters({"reddit": FailingAdapter("reddit", retryable=True)})
    post = await make_post(session, max_retries=2)
    before = post.scheduled_time

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "pending"
    assert post.retry_count == 1
    assert post.scheduled_time > before, "retry should be pushed into the future"
    assert outcome.retry_scheduled_for is not None


async def test_retry_never_reposts_a_platform_that_already_succeeded(
    session, patch_adapters
):
    """The guarantee that makes retries safe."""
    patch_adapters({"reddit": FailingAdapter("reddit", retryable=True)})
    post = await make_post(session, max_retries=2)

    for _ in range(3):
        post.status = "processing"
        await session.commit()
        await posting_service.execute_post(session, post)

    logs = (
        await session.execute(select(PostLog).where(PostLog.post_id == post.id))
    ).scalars().all()

    bluesky = [entry for entry in logs if entry.platform == "bluesky"]
    reddit = [entry for entry in logs if entry.platform == "reddit"]

    assert len(bluesky) == 1, "Bluesky was posted more than once"
    assert bluesky[0].status == "success"
    assert len(reddit) == 3, "Reddit should have been retried each round"
    assert post.status == "partial"


async def test_rate_limited_failures_are_logged_as_such(session, patch_adapters):
    patch_adapters(
        {"reddit": FailingAdapter("reddit", retryable=False, rate_limited=True)}
    )
    post = await make_post(session, max_retries=0)
    await posting_service.execute_post(session, post)

    entry = (
        await session.execute(
            select(PostLog).where(
                PostLog.post_id == post.id, PostLog.platform == "reddit"
            )
        )
    ).scalar_one()
    assert entry.status == "rate_limited"


async def test_attempt_numbers_increase_across_retries(session, patch_adapters):
    patch_adapters({"reddit": FailingAdapter("reddit", retryable=True)})
    post = await make_post(session, max_retries=2)

    for _ in range(3):
        post.status = "processing"
        await session.commit()
        await posting_service.execute_post(session, post)

    attempts = sorted(
        entry.attempt_number
        for entry in (
            await session.execute(
                select(PostLog).where(
                    PostLog.post_id == post.id, PostLog.platform == "reddit"
                )
            )
        ).scalars()
    )
    assert attempts == [1, 2, 3]


# --- content side effects ---


async def test_successful_quote_post_advances_the_cooldown(session, quotes):
    post = await make_post(
        session,
        content_type="quote",
        custom_text=None,
        platforms={"bluesky": {}},
    )

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"
    assert post.quote_id is not None

    quote = await session.get(Quote, post.quote_id)
    assert quote.last_posted is not None
    assert quote.times_posted == 1


async def test_failed_quote_post_does_not_burn_the_cooldown(session, quotes, patch_adapters):
    """A quote must not be marked used by a post that never went out."""
    patch_adapters({"bluesky": FailingAdapter("bluesky", retryable=False)})
    post = await make_post(
        session,
        content_type="quote",
        custom_text=None,
        platforms={"bluesky": {}},
        max_retries=0,
    )

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "failed"

    untouched = (
        await session.execute(select(Quote).where(Quote.last_posted.is_not(None)))
    ).unique().scalars().all()
    assert untouched == [], "a failed post consumed a quote's cooldown"


async def test_exhausted_quote_pool_skips_rather_than_fails(session, quotes):
    for quote in quotes:
        quote.last_posted = utcnow()
    await session.commit()

    post = await make_post(
        session, content_type="quote", custom_text=None, platforms={"bluesky": {}}
    )
    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "skipped"
    assert "no quote is available" in (outcome.message or "").lower()


async def test_video_posts_report_that_the_pipeline_is_not_built(session):
    post = await make_post(
        session, content_type="video", custom_text=None, platforms={"bluesky": {}}
    )
    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "skipped"
    assert "video" in (outcome.message or "").lower()


async def test_a_mastodon_post_flows_through_the_whole_pipeline(session, monkeypatch):
    """The adapter tests cover the API shape; this covers the wiring around it
    -- credentials decrypted out of the database, the registry choosing the
    real adapter over dry run, and one post_log row coming back."""
    import httpx

    from app.models import ApiCredential
    from app.security import encrypt_secret
    from services.platforms import mastodon, registry

    monkeypatch.setattr(registry.settings, "dry_run", False)

    session.add(
        ApiCredential(
            platform="mastodon",
            access_token=encrypt_secret("a-real-looking-token"),
            other_config={"instance_url": "https://example.social"},
        )
    )
    await session.commit()

    sent = {}

    def handler(request):
        sent["auth"] = request.headers.get("authorization")
        sent["url"] = str(request.url)
        return httpx.Response(
            200, json={"id": "9001", "url": "https://example.social/@t/9001"}
        )

    monkeypatch.setattr(
        mastodon,
        "build_client",
        lambda base_url, token: httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=httpx.MockTransport(handler),
        ),
    )

    post = await make_post(session, platforms={"mastodon": {"visibility": "unlisted"}})
    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted"
    assert sent["auth"] == "Bearer a-real-looking-token", "credential did not arrive"
    assert sent["url"] == "https://example.social/api/v1/statuses"

    logs = (
        (await session.execute(select(PostLog).where(PostLog.post_id == post.id)))
        .scalars()
        .all()
    )
    assert [(row.platform, row.status) for row in logs] == [("mastodon", "success")]
    assert logs[0].post_external_id == "9001"
