"""Threads: splitting per platform, the reply chain, and finishing one that stopped."""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.models import PostLog, PublishedPost, ScheduledPost
from hub.posting.services import posting_service, thread_split
from hub.posting.services.platforms.base import PlatformError, PostContent, PostResult
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter
from hub.posting.timeutils import format_local_input, utcnow

LONG = " ".join(f"Sentence number {i} says something worth reading." for i in range(1, 21))


# --- Splitting ----------------------------------------------------------------


def _words(text: str) -> list[str]:
    return text.split()


@pytest.mark.parametrize("adapter_cls", [BlueskyAdapter, ThreadsAdapter])
@pytest.mark.parametrize("numbered", [False, True])
def test_every_post_fits_and_no_word_is_lost(adapter_cls, numbered):
    adapter = adapter_cls({})
    parts = [LONG, "A short closing post.", "Emoji 👨‍👩‍👧‍👦 count as one on Bluesky " * 12]
    posts = thread_split.thread_posts(
        parts, adapter.max_text_length, adapter.text_length, numbered=numbered
    )
    assert len(posts) > len(parts)
    assert all(adapter.text_length(p) <= adapter.max_text_length for p in posts)
    sent = " ".join(posts)
    if numbered:
        total = len(posts)
        assert all(p.endswith(f" {i}/{total}") for i, p in enumerate(posts, start=1))
        sent = " ".join(p.rsplit(" ", 1)[0] for p in posts)
    assert _words(sent) == _words(" ".join(parts))


def test_a_short_part_is_left_alone_and_a_word_too_long_is_cut():
    assert thread_split.thread_posts(["One.", "Two."], 300, len, numbered=False) == ["One.", "Two."]
    assert thread_split.split_text("x" * 25, 10, len) == ["x" * 10, "x" * 10, "x" * 5]


def test_sentences_keep_their_closing_quotes():
    pieces = thread_split.split_text('He said "stop." Then he left. And that was that.', 20, len)
    assert pieces[0] == 'He said "stop."'


def test_paragraphs_are_preferred_to_sentences():
    text = "First paragraph, one line.\n\nSecond paragraph here."
    assert thread_split.split_text(text, 30, len) == ["First paragraph, one line.", "Second paragraph here."]


def test_a_platform_without_threads_gets_one_joined_post():
    content = PostContent(text="One.\n\nTwo.", thread=["One.", "Two."])
    shaped = posting_service.shape_for_platform(content, FacebookAdapter({}), {})
    assert shaped.thread == []
    assert shaped.content.text == "One.\n\nTwo."

    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert shaped.thread == ["One.", "Two."]
    assert shaped.content.text == "One."


# --- The reply chain --------------------------------------------------------


class Recorder(DryRunAdapter):
    """Bluesky's limits and counting; records replies, and can refuse one."""

    def __init__(self, fail_at: int | None = None, retryable: bool = False, fail_times: int = 99):
        super().__init__(BlueskyAdapter({}))
        self.replies: list[tuple[str | None, str]] = []
        self.fail_at = fail_at
        self.retryable = retryable
        self.fail_times = fail_times
        self.attempts = 0

    async def post_reply(self, root, parent, text, options=None):
        if self.fail_at is not None and len(self.replies) + 1 == self.fail_at and self.fail_times > 0:
            self.fail_times -= 1
            self.attempts += 1
            raise PlatformError("Bluesky is busy", retryable=self.retryable, http_status=503)
        self.replies.append((parent.external_id, text))
        return PostResult(external_id=f"reply-{len(self.replies)}", response={"uri": f"at://r/{len(self.replies)}", "cid": "c"})


@pytest.fixture
def use_adapter(monkeypatch):
    monkeypatch.setattr(posting_service, "THREAD_REPLY_DELAYS", (0.0, 0.0))

    def apply(adapter):
        async def fake(session, platform, *, force_dry_run=False):
            return adapter

        monkeypatch.setattr(posting_service.registry, "get_adapter", fake)

    return apply


async def _thread_post(session, parts, **fields) -> ScheduledPost:
    values = {
        "source": "manual",
        "content_type": "custom_text",
        "custom_text": "\n\n".join(parts),
        "platforms": {"bluesky": {}},
        "options": {"thread": {"parts": parts, "numbered": False}},
        "scheduled_time": utcnow(),
        "status": "processing",
    }
    values.update(fields)
    post = ScheduledPost(**values)
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def _progress(session, post_id):
    await session.rollback()
    log = (
        await session.execute(
            select(PostLog).where(PostLog.post_id == post_id, PostLog.status == "success")
        )
    ).scalar_one()
    return posting_service.log_thread(log)


async def test_a_thread_goes_out_as_a_chain_of_replies(session, use_adapter):
    adapter = Recorder()
    use_adapter(adapter)
    post = await _thread_post(session, ["First.", "Second.", "Third."])
    post_id = post.id

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"
    # Each reply answers the one before it.
    assert adapter.replies[0][1] == "Second."
    assert adapter.replies[1] == ("reply-1", "Third.")

    progress = await _progress(session, post_id)
    assert progress["sent"] == 3 and progress["error"] is None
    published = (await session.execute(select(PublishedPost).where(PublishedPost.post_id == post_id))).scalar_one()
    assert published.text_sent == "First."
    assert published.extra["thread"]["sent"] == 3


async def test_a_reply_that_fails_stops_the_thread_but_not_the_post(session, use_adapter):
    """The first post is live; failing the post would make a retry send it twice."""
    adapter = Recorder(fail_at=2)
    use_adapter(adapter)
    post = await _thread_post(session, ["One.", "Two.", "Three.", "Four."])
    post_id = post.id

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"
    progress = await _progress(session, post_id)
    assert progress["sent"] == 2
    assert progress["error"] == "Bluesky is busy"
    assert posting_service.thread_note(progress) == "thread: 2 of 4 posts sent; stopped: Bluesky is busy"

    # Finishing it starts at the first reply that did not go out.
    adapter.fail_at = None
    finished = await posting_service.finish_thread(session, post_id, "bluesky")
    assert [text for _, text in adapter.replies] == ["Two.", "Three.", "Four."]
    assert adapter.replies[1][0] == "reply-1", "the next reply answers the last one that went out"
    assert finished["sent"] == 4
    assert await posting_service.finish_thread(session, post_id, "bluesky") is None, "nothing left"


async def test_a_retryable_reply_is_tried_again_before_the_thread_stops(session, use_adapter):
    adapter = Recorder(fail_at=1, retryable=True, fail_times=1)
    use_adapter(adapter)
    post = await _thread_post(session, ["One.", "Two."])
    await posting_service.execute_post(session, post)
    assert adapter.attempts == 1
    assert [text for _, text in adapter.replies] == ["Two."]


async def test_a_retry_of_the_post_never_repeats_a_thread(session, use_adapter):
    adapter = Recorder(fail_at=1)
    use_adapter(adapter)
    post = await _thread_post(session, ["One.", "Two."], platforms={"bluesky": {}})
    post_id = post.id
    await posting_service.execute_post(session, post)
    await session.rollback()
    again = await session.get(ScheduledPost, post_id, populate_existing=True)
    again.status = "processing"
    await session.commit()

    adapter.fail_at = None
    outcome = await posting_service.execute_post(session, again)
    assert outcome.message == "Already posted."
    assert adapter.replies == []


async def test_a_dry_run_thread_finishes_as_a_dry_run(session, monkeypatch):
    """A thread begun as a dry run must never be finished on the real account."""
    monkeypatch.setattr(posting_service, "THREAD_REPLY_DELAYS", (0.0, 0.0))
    post = await _thread_post(session, ["One.", "Two."])
    post_id = post.id
    await posting_service.execute_post(session, post, force_dry_run=True)
    progress = await _progress(session, post_id)
    assert progress["dry_run"] is True and progress["sent"] == 2


# --- Compose and edit ---------------------------------------------------------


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


def _later() -> str:
    return format_local_input(utcnow() + timedelta(days=2))


async def test_compose_saves_a_thread_as_a_custom_text_post(client, session):
    response = await client.post(
        "/compose",
        data={
            "content_type": "thread",
            "platforms": ["bluesky", "facebook"],
            "thread_part": ["Opening post.", "", "Closing post."],
            "thread_numbered": "on",
            "scheduled_time": _later(),
        },
    )
    assert response.status_code == 303 and "created" in response.headers["location"]
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert post.content_type == "custom_text"
    assert post.custom_text == "Opening post.\n\nClosing post."
    assert post.options["thread"] == {"parts": ["Opening post.", "Closing post."], "numbered": True}


async def test_compose_refuses_a_one_post_thread(client, session):
    response = await client.post(
        "/compose",
        data={"content_type": "thread", "platforms": "bluesky", "thread_part": ["Only one."],
              "scheduled_time": _later()},
    )
    assert "two+posts" in response.headers["location"] or "two%20posts" in response.headers["location"]


async def test_the_edit_page_edits_the_parts_and_check_shows_the_split(client, session):
    post = await _thread_post(session, ["One.", "Two."], status="pending",
                              scheduled_time=utcnow() + timedelta(days=1))
    post_id = post.id
    html = (await client.get(f"/posts/{post_id}/edit")).text
    assert 'id="thread-editor"' in html and "One." in html

    check = await client.post(
        f"/api/posts/{post_id}/check",
        data={"platforms": ["bluesky", "facebook"], "thread_part": [LONG, "End."]},
    )
    verdicts = check.json()["platforms"]
    assert len(verdicts["bluesky"]["thread"]) > 2
    assert "thread" not in verdicts["facebook"], "Facebook gets one post"

    await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky",
              "thread_part": ["New one.", "New two.", "New three."]},
    )
    await session.rollback()
    post = await session.get(ScheduledPost, post_id, populate_existing=True)
    assert post.options["thread"]["parts"] == ["New one.", "New two.", "New three."]
    assert post.custom_text == "New one.\n\nNew two.\n\nNew three."


async def test_the_dashboard_offers_to_finish_a_stopped_thread(client, session, use_adapter):
    adapter = Recorder(fail_at=1)
    use_adapter(adapter)
    post = await _thread_post(session, ["One.", "Two."])
    post_id = post.id
    await posting_service.execute_post(session, post)

    html = (await client.get("/")).text
    assert f'data-finish-thread="{post_id}"' in html
    adapter.fail_at = None
    response = await client.post(f"/api/posts/{post_id}/finish-thread", data={"platform": "bluesky"})
    assert response.json()["ok"] is True
    html = (await client.get("/")).text
    assert f'data-finish-thread="{post_id}"' not in html
    assert "all 2 posts sent" in html


async def test_a_curator_thread_is_edited_as_a_thread_and_keeps_its_link(client, session):
    link = "https://www.reuters.com/fed"
    post = await _thread_post(
        session, ["One.", "Two."], status="pending", source="news_curator", external_ref="k" * 16,
        content_type="news_link", scheduled_time=utcnow() + timedelta(days=1),
        options={"thread": {"parts": ["One.", "Two."], "numbered": False}, "link": link,
                 "thread_link": "last", "news": {"link": link, "source": "Reuters"}},
    )
    post_id = post.id
    html = (await client.get(f"/posts/{post_id}/edit")).text
    assert 'id="thread-editor"' in html and "ends the last post" in html

    check = await client.post(
        f"/api/posts/{post_id}/check", data={"platforms": "bluesky", "thread_part": [LONG, "End."]}
    )
    verdict = check.json()["platforms"]["bluesky"]
    assert verdict["link_placement"] == "thread_last" and link in verdict["thread"][-1]

    response = await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "thread_part": ["New one.", "New two."]},
    )
    assert response.status_code == 303, response.text
    await session.rollback()
    post = await session.get(ScheduledPost, post_id, populate_existing=True)
    assert post.options["thread"]["parts"] == ["New one.", "New two."]
    assert post.options["link"] == link and post.options["edited_at"]
