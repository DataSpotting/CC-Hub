"""Links placed where the operator types [link 1], [link 2]... and the Threads rule."""

from __future__ import annotations

import pytest

from hub.posting.services import posting_service
from hub.posting.services.platforms.base import PlatformError, PostContent
from hub.posting.services.platforms.bluesky import BlueskyAdapter, short_label
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter

A = "https://www.reuters.com/markets/us/fed-holds-rates-steady-2026-10-05/"
B = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261005a.htm"
LONG = " ".join(f"Sentence {i} carries the argument a little further along." for i in range(1, 14))


def shape(adapter, **fields):
    content = PostContent(**{"text": fields.get("text", ""), **fields})
    return posting_service.shape_for_platform(content, adapter, {})


def test_markers_put_each_link_where_it_was_typed():
    text = "The Fed held [link 1]. The statement itself: [link 2]"
    shaped = shape(MastodonAdapter({}), text=text, links=[A, B])
    assert shaped.content.text == f"The Fed held {A}. The statement itself: {B}"
    assert shaped.link_placement == "inline" and shaped.comment_link is None
    with pytest.raises(PlatformError, match=r"\[link 3\], but the post has 2 links"):
        shape(MastodonAdapter({}), text="See [link 3]", links=[A, B])
    assert shape(MastodonAdapter({}), text="See [link]", links=[A]).content.text == f"See {A}"


def test_bluesky_shows_a_tidy_label_and_keeps_the_card():
    assert short_label(A) == "reuters.com/markets/us/fed-ho…" and len(short_label(A)) == 30
    assert short_label("https://npr.org/x.") == "npr.org/x."
    adapter = BlueskyAdapter({})
    shaped = shape(adapter, text="Statement: [link 2]", links=[A, B])
    assert shaped.link_placement == "card" and shaped.content.card_link == A
    assert B in shaped.content.text
    assert adapter.text_length(shaped.content.text) == len("Statement: ") + len(short_label(B))
    marked = shape(adapter, text="The Fed held [link 1].", links=[A])
    assert marked.content.card_link == A, "link 1 typed in the text still gets its card"


def test_unmarked_extra_links_close_a_single_post():
    shaped = shape(FacebookAdapter({}), text="Two sources.", links=[A, B])
    assert shaped.link_placement == "comment" and shaped.comment_link == A
    assert shaped.content.text.endswith(B) and A not in shaped.content.text


def test_threads_never_breaks_a_thread_with_a_link_comment():
    parts = [LONG, "And what it means."]
    shaped = shape(ThreadsAdapter({}), text="\n\n".join(parts), thread=parts, link=A)
    assert len(shaped.thread) >= 2
    assert shaped.comment_link is None and shaped.link_placement == "thread_last"
    assert A in shaped.thread[-1] and A not in shaped.thread[0]

    marked = ["Opening post.", "The report is here: [link 1]", "Last thoughts."]
    shaped = shape(ThreadsAdapter({}), text="\n\n".join(marked), thread=marked, link=A)
    assert shaped.thread[1] == f"The report is here: {A}" and A not in shaped.thread[0]
    assert shaped.comment_link is None

    refused = ["Read this: [link 1]", "More."]
    with pytest.raises(PlatformError, match=r"first post of a thread: move \[link 1\]"):
        shape(ThreadsAdapter({}), text="\n\n".join(refused), thread=refused, link=A)
    # The same thread is fine where links may lead.
    assert A in shape(MastodonAdapter({}), text="\n\n".join(refused), thread=refused, link=A).thread[0]


def test_one_threads_post_keeps_its_link_in_the_first_comment():
    shaped = shape(ThreadsAdapter({}), text="The Fed held, see [link 1]. Also [link 2]", links=[A, B])
    assert shaped.content.text == "The Fed held, see. Also"
    assert shaped.comment_link == f"{A}\n{B}"


def test_a_photo_thread_on_bluesky_puts_the_link_at_the_end_not_in_a_reply(tmp_path):
    photo = tmp_path / "p.jpg"
    photo.write_bytes(b"x")
    parts = [LONG, "Closing."]
    shaped = shape(BlueskyAdapter({}), text="\n\n".join(parts), thread=parts, link=A, image_paths=[photo])
    assert shaped.comment_link is None and A in shaped.thread[-1]


def test_a_closing_link_keeps_words_with_it():
    full = "x" * 280
    parts = ["Opening.", full]
    shaped = shape(MastodonAdapter({}), text="\n\n".join(parts), thread=parts, links=[A, B],
                   thread_link_last=True)
    last = shaped.thread[-1]
    assert B in last and last.split("\n\n")[0].strip() != "", "never a post of links alone"


async def test_the_check_names_threads_for_a_link_in_its_first_post(session):
    from hub.posting.services import post_check

    content = PostContent(text="Read [link 1]\n\nMore.", thread=["Read [link 1]", "More."], link=A)
    verdicts = await post_check.check_platforms(
        session, content, {"threads": {}, "mastodon": {}}, require_credentials=False,
        scratch_prefix="t",
    )
    assert not verdicts["threads"]["ok"] and "first post" in verdicts["threads"]["error"]
    assert verdicts["mastodon"]["ok"]


# --- Compose and the edit page ---------------------------------------------------

from datetime import timedelta  # noqa: E402

import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hub.posting.models import ScheduledPost  # noqa: E402
from hub.posting.timeutils import format_local_input, utcnow  # noqa: E402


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
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("pw"))
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver",
                           follow_redirects=False) as c:
        await c.post("/login", data={"password": "pw", "next": "/"})
        yield c


def _later() -> str:
    return format_local_input(utcnow() + timedelta(days=2))


async def test_compose_takes_links_and_places_them(client, session):
    response = await client.post("/compose", data={
        "content_type": "custom_text", "platforms": ["bluesky", "mastodon"],
        "custom_text": "The Fed held [link 1]; the statement: [link 2]",
        "links": f"{A}\n\n{B}\n", "scheduled_time": _later(),
    })
    assert response.status_code == 303 and "created" in response.headers["location"]
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert post.options["links"] == [A, B]

    bad = await client.post("/compose", data={
        "content_type": "custom_text", "platforms": "mastodon", "custom_text": "x",
        "links": "not a link", "scheduled_time": _later(),
    })
    assert "error=" in bad.headers["location"]


async def test_compose_refuses_a_link_in_a_threads_first_post_and_notes_left_off_tags(client, session):
    refused = await client.post("/compose", data={
        "content_type": "thread", "platforms": ["threads"],
        "thread_part": ["Read [link 1]", "More."], "links": A, "scheduled_time": _later(),
    })
    assert "error=" in refused.headers["location"] and "first+post" in refused.headers["location"]

    full = "z" * 296
    noted = await client.post("/compose", data={
        "content_type": "custom_text", "platforms": ["bluesky"], "custom_text": full,
        "hashtags": "#savings #money", "scheduled_time": _later(),
    }, follow_redirects=True)
    assert "#savings #money won" in noted.text and "left off" in noted.text


async def test_the_edit_page_saves_links_and_its_check_warns(client, session):
    post = ScheduledPost(source="manual", content_type="custom_text", custom_text="See [link 2].",
                         platforms={"bluesky": {}}, options={"links": [A, B]}, status="pending",
                         scheduled_time=utcnow() + timedelta(days=1))
    session.add(post)
    await session.commit()
    post_id = post.id
    html = (await client.get(f"/posts/{post_id}/edit")).text
    assert 'name="links"' in html and B in html

    check = await client.post(f"/api/posts/{post_id}/check", data={
        "platforms": "bluesky", "custom_text": "z" * 296, "hashtags": "#savings", "links": "",
    })
    verdict = check.json()["platforms"]["bluesky"]
    assert verdict["warnings"] == ["Bluesky: #savings won't fit and will be left off."]

    await client.post(f"/posts/{post_id}/edit", data={
        "scheduled_time": _later(), "platforms": "bluesky", "custom_text": "Now [link 1].", "links": B,
    })
    await session.rollback()
    post = await session.get(ScheduledPost, post_id, populate_existing=True)
    assert post.options["links"] == [B]


def test_an_auto_thread_that_fits_once_its_links_are_in_stays_within_the_limit():
    """Regression: the closing link was fitted against the whole 500, ignoring
    the room the first link needs on the same (only) post -- 470 + 25 + 25 on
    Mastodon, refused at send time instead of split."""
    adapter = MastodonAdapter({})
    text = "Word " * 94  # 470 characters
    shaped = shape(adapter, text=text, thread=[text], links=[A, B])
    posts = shaped.thread or [shaped.content.text]
    assert all(adapter.text_length(p) <= adapter.max_text_length for p in posts), [
        adapter.text_length(p) for p in posts
    ]
    joined = "\n".join(posts)
    assert A in joined and B in joined


def test_a_first_posts_own_tags_leave_room_for_its_link():
    adapter = MastodonAdapter({})
    first, second = "y" * 460, "Second part."
    shaped = shape(adapter, text=f"{first}\n\n{second}", thread=[first, second], links=[A],
                   thread_hashtags=[["books", "reading"], []])
    assert adapter.text_length(shaped.thread[0]) <= adapter.max_text_length
    assert A in shaped.thread[0]
