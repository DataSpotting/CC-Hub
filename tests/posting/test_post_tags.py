"""A post's own hashtags, and a post that becomes a thread only where it is too long."""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.models import PostLog, ScheduledPost
from hub.posting.services import posting_service
from hub.posting.services.content_builder import build_content
from hub.posting.services.platforms.base import PostContent
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.services.platforms.reddit import RedditAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter
from hub.posting.timeutils import format_local_input, utcnow

NEARLY_FULL = "x" * 291  # Bluesky's 300: "\n\n#savings" is 10 more, one too many


def _shape(adapter, **content):
    return posting_service.shape_for_platform(PostContent(**content), adapter, {})


# --- Hashtags --------------------------------------------------------------------


def test_a_tag_that_would_go_over_is_dropped_only_there():
    content = {"text": NEARLY_FULL, "hashtags": ["savings"]}
    bluesky = _shape(BlueskyAdapter({}), **content)
    assert bluesky.content.text == NEARLY_FULL
    assert bluesky.tags_added == []
    facebook = _shape(FacebookAdapter({}), **content)
    assert facebook.content.text == NEARLY_FULL + "\n\n#savings"


def test_tags_that_fit_are_kept_in_order_and_the_first_misfit_ends_the_line():
    text = "x" * 280  # room for "\n\n#a #bb" but not the long one after it
    shaped = _shape(BlueskyAdapter({}), text=text, hashtags=["a", "bb", "averyverylongtag", "c"])
    assert shaped.content.text.endswith("\n\n#a #bb")
    assert shaped.tags_added == ["#a", "#bb"]


@pytest.mark.parametrize("adapter_cls", [ThreadsAdapter, RedditAdapter])
def test_threads_and_reddit_never_get_the_tags(adapter_cls):
    shaped = _shape(adapter_cls({}), text="Short.", hashtags=["savings"])
    assert "#savings" not in shaped.content.text


# --- Thread only where too long ----------------------------------------------------


def test_too_long_for_bluesky_becomes_a_thread_there_and_one_post_elsewhere():
    text = "A sentence that carries on. " * 15  # about 420 characters
    content = {"text": text.strip(), "thread": [text.strip()]}
    assert len(_shape(BlueskyAdapter({}), **content).thread) == 2
    assert _shape(MastodonAdapter({}), **content).thread == [], "fits Mastodon's 500"
    assert _shape(FacebookAdapter({}), **content).thread == []


def test_a_tag_that_does_not_fit_is_left_off_with_a_warning_never_a_post_of_its_own():
    """The operator's rule: no post is ever only hashtags. (It used to be moved
    into a post of its own; Bluesky then posted a reply of nothing but tags.)"""
    shaped = _shape(BlueskyAdapter({}), text=NEARLY_FULL, thread=[NEARLY_FULL], hashtags=["savings"])
    assert shaped.thread == [] and shaped.content.text == NEARLY_FULL
    assert shaped.tags_added == []
    assert shaped.warnings == ["Bluesky: #savings won't fit and will be left off."]

    long_thread = ["A first post. " * 10, NEARLY_FULL]
    shaped = _shape(BlueskyAdapter({}), text="\n\n".join(long_thread), thread=long_thread,
                    hashtags=["savings", "money"])
    assert len(shaped.thread) == 2 and shaped.thread[-1] == NEARLY_FULL
    assert not any(post.lstrip().startswith("#") for post in shaped.thread)
    assert "#savings #money" in shaped.warnings[0]


def test_a_post_that_fits_with_its_tags_stays_one_post():
    shaped = _shape(BlueskyAdapter({}), text="Short.", thread=["Short."], hashtags=["savings"])
    assert shaped.thread == []
    assert shaped.content.text == "Short.\n\n#savings"


def test_a_written_thread_puts_its_tags_on_the_last_post():
    shaped = _shape(BlueskyAdapter({}), text="One.\n\nTwo.", thread=["One.", "Two."], hashtags=["savings"])
    assert shaped.thread == ["One.", "Two.\n\n#savings"]


async def test_the_options_reach_the_content(session):
    post = ScheduledPost(
        content_type="custom_text", custom_text="Hello.", platforms={"bluesky": {}},
        options={"hashtags": ["savings"], "auto_thread": True},
        scheduled_time=utcnow(), status="pending",
    )
    session.add(post)
    await session.commit()
    content, _ = await build_content(session, post)
    assert content.hashtags == ["savings"]
    assert content.thread == ["Hello."]


async def test_an_auto_thread_post_sends_a_thread_only_where_needed(session, monkeypatch):
    monkeypatch.setattr(posting_service, "THREAD_REPLY_DELAYS", (0.0, 0.0))
    text = ("A sentence that carries on. " * 15).strip()
    post = ScheduledPost(
        content_type="custom_text", custom_text=text,
        platforms={"bluesky": {}, "mastodon": {}},
        options={"auto_thread": True, "hashtags": ["savings"]},
        scheduled_time=utcnow(), status="processing",
    )
    session.add(post)
    await session.commit()
    post_id = post.id
    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"

    await session.rollback()
    logs = {
        row.platform: posting_service.log_thread(row)
        for row in (await session.execute(select(PostLog).where(PostLog.post_id == post_id))).scalars()
    }
    assert logs["bluesky"]["sent"] == 2, "the tags join the second post, which has room"
    assert logs["bluesky"]["posts"][-1].endswith("\n\n#savings")
    assert logs["mastodon"] is None, "it fits Mastodon, tags and all"


# --- Compose and edit ---------------------------------------------------------------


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


async def test_compose_keeps_the_tags_and_the_thread_choice(client, session):
    await client.post(
        "/compose",
        data={
            "content_type": "custom_text", "platforms": "bluesky", "custom_text": "Hello.",
            "hashtags": "#savings, money #Savings budget-tips", "auto_thread": "on",
            "scheduled_time": _later(),
        },
    )
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert post.options["hashtags"] == ["savings", "money", "budgettips"]
    assert post.options["auto_thread"] is True


async def test_compose_offers_the_thread_and_names_the_hashtag_platforms(client):
    html = (await client.get("/compose")).text
    assert 'id="auto-thread-offer"' in html
    hint = html[html.index('id="hashtags"'):][:900]
    for name in ("Bluesky", "Facebook", "Instagram", "Mastodon"):
        assert name in hint
    assert "Reddit" not in hint and "Threads," not in hint


async def test_the_edit_page_changes_and_clears_the_tags(client, session):
    post = ScheduledPost(
        content_type="custom_text", custom_text="Hello.", platforms={"bluesky": {}},
        options={"hashtags": ["savings"], "auto_thread": True},
        scheduled_time=utcnow() + timedelta(days=1), status="pending",
    )
    session.add(post)
    await session.commit()
    post_id = post.id

    html = (await client.get(f"/posts/{post_id}/edit")).text
    assert 'value="#savings"' in html
    assert 'name="auto_thread" id="auto_thread" style="width:auto;margin:0" checked' in html

    check = await client.post(
        f"/api/posts/{post_id}/check",
        data={"platforms": "bluesky", "custom_text": NEARLY_FULL, "hashtags": "savings"},
    )
    assert check.json()["platforms"]["bluesky"]["hashtags"] == []

    await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "Hello.", "hashtags": ""},
    )
    await session.rollback()
    post = await session.get(ScheduledPost, post_id, populate_existing=True)
    assert "hashtags" not in (post.options or {})
    assert "auto_thread" not in (post.options or {})
