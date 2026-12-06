"""published_posts: one clean row per live post, and what retries leave behind."""

from __future__ import annotations

from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import (
    Author,
    AuthorImage,
    PostLog,
    PublishedPost,
    Quote,
    ScheduledPost,
)
from hub.posting.services import posting_service
from hub.posting.services.platforms.base import PlatformError, PostResult
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.timeutils import utcnow

_names = iter(range(1_000_000))


class _Adapter(DryRunAdapter):
    """Accepts every post, remembers what it got, counts characters like len()."""

    def __init__(self, name, limit=2200, **flags):
        super().__init__(None)
        self.name = name
        self.display_name = name
        self.max_text_length = limit
        self.uses_hashtags = flags.get("uses_hashtags", True)
        self.topic_option = flags.get("topic_option")
        self.sent = None

    async def post(self, content, options=None):
        self.sent = content.text
        return PostResult(
            external_id=f"{self.name}-id-{next(_names)}",
            url=f"https://{self.name}.test/p/{next(_names)}",
            response={"ok": True, "platform": self.name},
        )


class _Flaky(_Adapter):
    """Fails the first ``failures`` posts, then accepts."""

    def __init__(self, name, failures=1, retryable=True):
        super().__init__(name)
        self.failures = failures
        self.retryable = retryable

    async def post(self, content, options=None):
        if self.failures > 0:
            self.failures -= 1
            raise PlatformError(f"{self.name} is down", retryable=self.retryable, http_status=503)
        return await super().post(content, options)


async def _post(session, *, platforms, field="Self-Help", text="Be the change.", quote=True,
                content_type="quote", max_retries=2, author=None):
    if quote:
        author = author or Author(name=f"Writer {next(_names)}", field=field)
        if author.id is None:
            session.add(author)
            await session.commit()
        row = Quote(text=text, author_id=author.id, status="active")
        session.add(row)
        await session.commit()
        quote_id = row.id
    else:
        quote_id = None
    post = ScheduledPost(
        source="manual", content_type=content_type, quote_id=quote_id,
        custom_text=None if quote else "Plain words.",
        platforms={name: {} for name in platforms}, scheduled_time=utcnow(),
        status="processing", cooldown_days=0, max_retries=max_retries,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


def _use(monkeypatch, adapters):
    async def fake(session, platform, *, force_dry_run=False):
        return adapters[platform]

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)


async def _rows(session, post_id=None):
    await session.rollback()
    query = select(PublishedPost).order_by(PublishedPost.id)
    if post_id is not None:
        query = query.where(PublishedPost.post_id == post_id)
    rows = list((await session.execute(query)).scalars().all())
    for row in rows:  # keep them readable after a later rollback expires the session
        session.expunge(row)
    return rows


async def _logs(session, post_id):
    await session.rollback()
    logs = list(
        (await session.execute(
            select(PostLog).where(PostLog.post_id == post_id).order_by(PostLog.id)
        )).scalars()
    )
    for log in logs:
        session.expunge(log)
    return logs


# --- one row per platform, with the context ---


async def test_each_platform_gets_a_row_with_what_it_received(session, monkeypatch):
    post = await _post(session, platforms=["small", "big"], field="Civil Rights")
    post_id = post.id
    built_len = len("“Be the change.”\n\n— ")  # the quote wrapper, before the author
    adapters = {"small": _Adapter("small", limit=built_len + 40), "big": _Adapter("big")}
    _use(monkeypatch, adapters)

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"

    rows = {r.platform: r for r in await _rows(session, post_id)}
    assert set(rows) == {"small", "big"}
    big, small = rows["big"], rows["small"]

    assert big.external_id.startswith("big-id-") and big.permalink.startswith("https://big.test/")
    assert big.origin == "system" and big.status == "live"
    assert big.attempt_number == 1 and big.prior_failures == 0
    assert big.content_type == "quote" and big.image_count == 0
    assert big.quote_text == "Be the change." and big.author_field == "Civil Rights"
    assert big.author_name.startswith("Writer ")
    assert big.text_sent == adapters["big"].sent
    assert big.hashtags_sent == "#wordstoliveby #quote #qotd #CivilRights"
    assert big.extra["response"] == {"ok": True, "platform": "big"}

    # The smaller platform got fewer tags, and the row says exactly which.
    assert small.text_sent == adapters["small"].sent
    assert len(small.hashtags_sent.split()) < len(big.hashtags_sent.split())
    assert small.text_sent != big.text_sent

    logs = await _logs(session, post_id)
    assert {r.post_log_id for r in rows.values()} == {entry.id for entry in logs}


async def test_a_custom_post_is_recorded_without_a_quote(session, monkeypatch):
    post = await _post(session, platforms=["big"], quote=False, content_type="custom_text")
    _use(monkeypatch, {"big": _Adapter("big")})

    await posting_service.execute_post(session, post)

    (row,) = await _rows(session)
    assert row.content_type == "custom_text" and row.quote_id is None
    assert row.quote_text is None and row.text_sent == "Plain words."


async def test_a_row_records_its_links_and_where_the_first_went(session, monkeypatch):
    plain = await _post(session, platforms=["big"], quote=False, content_type="custom_text")
    linked = await _post(session, platforms=["big"], quote=False, content_type="custom_text")
    linked.options = {"link": "https://example.org/story", "links": ["https://example.org/story", "https://example.org/two"]}
    await session.commit()
    plain_id, linked_id = plain.id, linked.id
    _use(monkeypatch, {"big": _Adapter("big")})

    await posting_service.execute_post(session, plain)
    await posting_service.execute_post(session, linked)

    (none,) = await _rows(session, plain_id)
    (row,) = await _rows(session, linked_id)
    # 0 is written, so "no link" is told apart from an older row that never recorded it.
    assert none.extra["links"] == 0 and "link_placement" not in none.extra
    assert row.extra["links"] == 2 and row.extra["link_placement"] == "post"
    assert "https://example.org/story" in row.text_sent


async def test_a_card_post_records_the_render_context(session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    author = Author(name="Photographed", field="Poetry")
    session.add(author)
    await session.commit()
    photo = tmp_path / "p.jpg"
    Image.new("RGB", (800, 800), (90, 120, 160)).save(photo, "JPEG")
    image = AuthorImage(
        author_id=author.id, image_path=str(photo), credit="Jane Doe", license="CC BY-SA 4.0"
    )
    session.add(image)
    await session.commit()
    image_id = image.id

    post = await _post(session, platforms=["big"], content_type="quote_image", author=author)
    _use(monkeypatch, {"big": _Adapter("big")})

    await posting_service.execute_post(session, post)

    (row,) = await _rows(session)
    assert row.image_count == 1 and row.card_preset == "square"
    assert row.author_image_id == image_id
    assert row.attribution == "Photo: Jane Doe, CC BY-SA 4.0"
    assert row.card_theme and "|" in row.card_theme


async def test_threads_style_topic_is_recorded(session, monkeypatch):
    post = await _post(session, platforms=["threads"])
    adapter = _Adapter("threads", uses_hashtags=False, topic_option="topic_tag")
    _use(monkeypatch, {"threads": adapter})

    await posting_service.execute_post(session, post)

    (row,) = await _rows(session)
    assert row.topic == "Quotes" and row.hashtags_sent is None and "#" not in row.text_sent


# --- partial failure and retry ---


async def test_a_retry_adds_only_the_platform_that_was_outstanding(session, monkeypatch):
    post = await _post(session, platforms=["good", "flaky"])
    post_id = post.id
    adapters = {"good": _Adapter("good"), "flaky": _Flaky("flaky", failures=1)}
    _use(monkeypatch, adapters)

    first = await posting_service.execute_post(session, post)
    assert first.status == "pending"  # a retry is scheduled
    assert [r.platform for r in await _rows(session, post_id)] == ["good"]

    await session.refresh(post)
    second = await posting_service.execute_post(session, post)
    assert second.status == "posted"

    rows = {r.platform: r for r in await _rows(session, post_id)}
    assert set(rows) == {"good", "flaky"}  # not three: 'good' was not sent again
    assert (rows["good"].attempt_number, rows["good"].prior_failures) == (1, 0)
    assert (rows["flaky"].attempt_number, rows["flaky"].prior_failures) == (2, 1)

    logs = await _logs(session, post_id)
    assert [(e.platform, e.status, e.attempt_number) for e in logs] == [
        ("good", "success", 1),
        ("flaky", "failed", 1),
        ("flaky", "success", 2),
    ]
    assert rows["flaky"].post_log_id == logs[-1].id  # linked to the success row


async def test_manual_retry_after_the_automatic_ones_keeps_attempt_numbers_distinct(
    session, monkeypatch
):
    post = await _post(session, platforms=["good", "flaky"], max_retries=0)
    post_id = post.id
    _use(monkeypatch, {"good": _Adapter("good"), "flaky": _Flaky("flaky", failures=1, retryable=False)})

    first = await posting_service.execute_post(session, post)
    assert first.status == "partial"

    # What the Retry button does: run it again, with retry_count still 0.
    await session.refresh(post)
    assert post.retry_count == 0
    second = await posting_service.execute_post(session, post)
    assert second.status == "posted"

    attempts = [(e.platform, e.attempt_number) for e in await _logs(session, post_id)]
    assert attempts == [("good", 1), ("flaky", 1), ("flaky", 2)]  # 2, not a repeated 1

    rows = {r.platform: r for r in await _rows(session, post_id)}
    assert rows["flaky"].attempt_number == 2 and rows["flaky"].prior_failures == 1


async def test_a_retry_after_partial_success_uses_the_same_quote(session, monkeypatch):
    # A recurring-style post: no quote fixed until something goes out.
    author = Author(name=f"Writer {next(_names)}", field="Poetry")
    session.add(author)
    await session.commit()
    quotes = [Quote(text=f"Quote number {n}.", author_id=author.id, status="active",
                    times_posted=n * 5) for n in range(3)]
    session.add_all(quotes)
    await session.commit()

    post = ScheduledPost(
        source="recurring_quote", content_type="quote", platforms={"good": {}, "flaky": {}},
        scheduled_time=utcnow(), status="processing", cooldown_days=0, max_retries=2,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    post_id = post.id
    _use(monkeypatch, {"good": _Adapter("good"), "flaky": _Flaky("flaky", failures=1)})

    await posting_service.execute_post(session, post)
    await session.refresh(post)  # what a fresh session sees on the retry
    await posting_service.execute_post(session, post)

    rows = await _rows(session, post_id)
    assert len(rows) == 2 and len({r.quote_id for r in rows}) == 1
    assert len({r.quote_text for r in rows}) == 1


async def test_a_total_failure_leaves_no_history_rows(session, monkeypatch):
    post = await _post(session, platforms=["a", "b"], max_retries=0)
    _use(monkeypatch, {"a": _Flaky("a", retryable=False), "b": _Flaky("b", retryable=False)})

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "failed" and await _rows(session) == []


# --- it can never hurt the send ---


async def test_already_succeeded_still_decides_when_history_is_empty(session, monkeypatch):
    post = await _post(session, platforms=["good", "flaky"])
    post_id = post.id
    adapters = {"good": _Adapter("good"), "flaky": _Flaky("flaky", failures=1)}
    _use(monkeypatch, adapters)
    await posting_service.execute_post(session, post)

    await session.rollback()
    for row in await _rows(session, post_id):  # the history table is lost or emptied
        await session.delete(row)
    await session.commit()

    good_calls = []
    original = adapters["good"].post

    async def spy(content, options=None):
        good_calls.append(1)
        return await original(content, options)

    adapters["good"].post = spy
    await session.refresh(post)
    await posting_service.execute_post(session, post)

    assert good_calls == []  # post_log alone kept it from double-posting


async def test_a_failure_building_the_history_row_does_not_stop_the_post(session, monkeypatch):
    post = await _post(session, platforms=["a", "b"])
    post_id = post.id
    _use(monkeypatch, {"a": _Adapter("a"), "b": _Adapter("b")})

    def boom(**kwargs):
        raise RuntimeError("bug in the history code")

    monkeypatch.setattr(posting_service, "_published_row", boom)

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted" and outcome.succeeded == ["a", "b"]
    assert [e.status for e in await _logs(session, post_id)] == ["success", "success"]
    assert await _rows(session) == []


async def test_a_failed_history_insert_keeps_the_log_row(session, monkeypatch):
    first = await _post(session, platforms=["dup"])
    adapter = _Adapter("dup")

    async def same_id(content, options=None):
        return PostResult(external_id="the-same-id", url=None, response={})

    adapter.post = same_id
    _use(monkeypatch, {"dup": adapter})
    await posting_service.execute_post(session, first)

    second = await _post(session, platforms=["dup"])
    second_id = second.id
    outcome = await posting_service.execute_post(session, second)  # violates the unique key

    assert outcome.status == "posted"
    assert [e.status for e in await _logs(session, second_id)] == ["success"]
    assert len(await _rows(session)) == 1  # only the first made it in


# --- the row outlives what it describes ---


async def test_deleting_the_post_or_editing_the_quote_does_not_change_history(session, monkeypatch):
    post = await _post(session, platforms=["big"], text="Original words.")
    post_id, quote_id = post.id, post.quote_id
    _use(monkeypatch, {"big": _Adapter("big")})
    await posting_service.execute_post(session, post)

    await session.rollback()
    quote = await session.get(Quote, quote_id)
    quote.text = "Edited later."
    await session.commit()
    (row,) = await _rows(session)
    assert row.quote_text == "Original words."

    await session.rollback()
    scheduled = await session.get(ScheduledPost, post_id)
    await session.delete(scheduled)
    await session.commit()
    await session.delete(await session.get(Quote, quote_id))
    await session.commit()

    (row,) = await _rows(session)
    assert row.post_id is None and row.post_log_id is None and row.quote_id is None
    assert row.quote_text == "Original words." and row.external_id  # still says what went out
