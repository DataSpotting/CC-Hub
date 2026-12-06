"""Posting fan-out, partial failures and retries."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from hub.posting.models import PostLog, Quote, ScheduledPost
from hub.posting.services import posting_service
from hub.posting.services.platforms.base import PlatformError, PostContent, PostResult
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.timeutils import utcnow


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


class SpyAdapter(DryRunAdapter):
    """Reports what a second connection can already see when it is reached."""

    def __init__(self, name: str):
        super().__init__(None)
        self.name = name
        self.display_name = name
        self.committed_before: int | None = None

    async def post(self, content: PostContent, options=None) -> PostResult:
        import hub.posting.database as database

        async with database.SessionLocal() as other:
            self.committed_before = (
                await other.execute(
                    select(func.count())
                    .select_from(PostLog)
                    .where(PostLog.post_id == self.post_id)
                )
            ).scalar_one()
        return await super().post(content, options)


async def test_each_platform_outcome_is_durable_before_the_next_is_tried(
    session, patch_adapters
):
    """What makes re-running an abandoned post safe.

    already_succeeded() only protects against a double-send if the rows it
    reads survived the crash. Held uncommitted until the end of the run, they
    would be rolled back by exactly the failure that causes the re-attempt.
    """
    post = await make_post(session)
    # Spy on whichever platform goes second. Not a fixed name: JSONB, as
    # MySQL's JSON did, re-orders object keys on the way back out (shorter
    # first), so a post written as {bluesky, reddit} is read, and fanned out,
    # as {reddit, bluesky}.
    first, second = list(posting_service.normalise_platforms(post.platforms))
    spy = SpyAdapter(second)
    spy.post_id = post.id
    patch_adapters({second: spy})

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted"
    assert spy.committed_before == 1, (
        f"{first}'s log row was not committed before {second} was contacted"
    )


async def test_a_reclaimed_post_does_not_repost_where_it_already_succeeded(
    session, patch_adapters
):
    """The end of the abandoned-post path: reclaim, re-run, no double-send."""
    post = await make_post(session)

    # A first run that reached Bluesky and then died before finishing, exactly
    # as scheduler.reclaim_abandoned() finds it.
    session.add(
        PostLog(
            post_id=post.id,
            platform="bluesky",
            status="success",
            post_external_id="at://already-sent",
            attempt_number=1,
        )
    )
    post.status = "processing"
    await session.commit()

    post.status = "pending"  # what reclaim_abandoned does
    await session.commit()
    post.status = "processing"  # what the re-fire's claim() does
    await session.commit()

    await posting_service.execute_post(session, post)

    bluesky = (
        (
            await session.execute(
                select(PostLog).where(
                    PostLog.post_id == post.id, PostLog.platform == "bluesky"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(bluesky) == 1, "Bluesky was sent the post twice"
    assert bluesky[0].post_external_id == "at://already-sent"
    assert post.status == "posted"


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


async def test_a_retry_after_a_partial_failure_counts_once_and_resends_the_same_card(
    session, quotes, patch_adapters
):
    """Regression: every retry re-applied the side effects, so a quote and its
    photo were counted once per attempt, and a quote_image retry drew the next
    photo in the rotation -- a different card from the one already out."""
    from PIL import Image

    from hub.posting.config import settings
    from hub.posting.models import AuthorImage, PublishedPost

    images = []
    for name in ("one.jpg", "two.jpg"):
        path = settings.media_root / name
        Image.new("RGB", (600, 600), (90, 120, 160)).save(path, "JPEG")
        images.append(AuthorImage(author_id=quotes[0].author_id, image_path=str(path)))
    session.add_all(images)
    await session.commit()

    class FailsOnce(FailingAdapter):
        calls = 0

        async def post(self, content, options=None):
            FailsOnce.calls += 1
            if FailsOnce.calls == 1:
                return await super().post(content, options)
            return await DryRunAdapter.post(self, content, options)

    patch_adapters({"reddit": FailsOnce("reddit", retryable=True)})
    post = await make_post(
        session, content_type="quote_image", custom_text=None, quote_id=quotes[0].id
    )
    first = await posting_service.execute_post(session, post)
    assert first.status == "pending" and first.succeeded == ["bluesky"]

    post.status = "processing"
    await session.commit()
    second = await posting_service.execute_post(session, post)
    assert second.status == "posted"

    await session.rollback()
    quote = await session.get(Quote, quotes[0].id)
    assert quote.times_posted == 1
    photos = [await session.get(AuthorImage, image.id) for image in images]
    assert sorted(p.times_used for p in photos) == [0, 1]

    sent = (
        await session.execute(select(PublishedPost.author_image_id).where(PublishedPost.post_id == post.id))
    ).scalars().all()
    assert len(sent) == 2 and len(set(sent)) == 1, "the retry sent a different card"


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


async def test_plain_quote_post_carries_an_attached_photo(session, quotes, tmp_path, monkeypatch):
    """A plain quote (no generated card) can still carry an uploaded photo --
    sent from its public copy, which is what lets Instagram and Threads take it."""
    from PIL import Image

    from hub.posting.config import settings
    from hub.posting.services.content_builder import build_content, public_image_path

    monkeypatch.setattr(settings, "media_root", tmp_path)
    image = tmp_path / "uploads" / "author.png"
    image.parent.mkdir(parents=True)
    Image.new("RGB", (40, 30), (200, 10, 10)).save(image)

    post = await make_post(
        session,
        content_type="quote",
        custom_text=None,
        platforms={"bluesky": {}},
        options={"image_paths": [str(image)]},
    )

    content, _side_effects = await build_content(session, post)
    assert content.image_paths == [public_image_path(post.id)]
    assert content.image_paths[0].is_relative_to(settings.generated_dir)
    with Image.open(content.image_paths[0]) as copy:
        assert copy.format == "JPEG" and copy.size == (40, 30)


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

    from hub.posting.models import ApiCredential
    from hub.posting.security import encrypt_secret
    from hub.posting.services.platforms import mastodon, registry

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


# --- headline trimming ---


@pytest.mark.parametrize("author_length", [0, 10, 255, 277, 300, 500])
def test_a_headline_never_exceeds_the_limit(author_length):
    """A long enough author name drove the budget to zero or below.

    text[:budget - 1] then counts from the end, so instead of trimming it
    returned nearly the whole quote -- a 480-character title against Reddit's
    300-character cap, rejected as invalid content. authors.name is 255, which
    keeps the budget positive today; this does not rely on that.
    """
    from hub.posting.services.content_builder import _quote_headline

    author = "A" * author_length if author_length else None
    headline = _quote_headline("B" * 500, author)

    assert len(headline) <= 280


def test_a_headline_still_trims_on_a_word_boundary():
    from hub.posting.services.content_builder import _quote_headline

    text = "The quick brown fox jumps over the lazy dog. " * 20
    headline = _quote_headline(text, "Aesop")

    assert headline.endswith("— Aesop")
    assert "…" in headline
    # The ellipsis replaces a whole word, not half of one.
    body = headline.split("…")[0]
    assert text.startswith(body)
    assert not body.endswith(" ")


async def test_a_note_that_cannot_be_saved_does_not_fail_the_rest_of_the_send(session, monkeypatch):
    """Regression: a failed commit while noting the link comment rolled back,
    expired the post and its rows, and the next read of any of them raised --
    failing a post that had already gone out, and the platforms after it."""
    real_commit = session.commit
    state = {"fail_next": False}

    async def commit():
        if state["fail_next"]:
            state["fail_next"] = False
            raise RuntimeError("the database went away for a moment")
        await real_commit()

    async def comment(adapter, result, link):
        state["fail_next"] = True  # the commit that records this note
        return "ok: c1"

    monkeypatch.setattr(posting_service, "_post_link_comment", comment)
    post = await make_post(
        session,
        platforms={"bluesky": {"link_placement": "comment"}, "mastodon": {}},
        options={"links": ["https://example.com/story"]},
    )
    post_id = post.id
    monkeypatch.setattr(session, "commit", commit)

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted" and set(outcome.succeeded) == {"bluesky", "mastodon"}
    await session.rollback()
    assert (await session.get(ScheduledPost, post_id, populate_existing=True)).status == "posted"
