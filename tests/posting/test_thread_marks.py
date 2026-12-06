"""A thread typed as "---" lines in the message box, as in the curator's drafts."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from hub.posting.models import ScheduledPost
from hub.posting.services import thread_marks
from hub.posting.timeutils import format_local_input, utcnow
from tests.posting.test_threads import client  # noqa: F401  (fixture)


def test_dashes_split_the_text_whatever_the_line_breaks():
    thread = thread_marks.thread_from_text("One.\r\n---\r\nTwo.\r\n—\r\nThree.")
    assert thread == {"parts": ["One.", "Two.", "Three."], "numbered": False}


def test_no_split_is_no_thread_and_a_dash_inside_a_line_is_words():
    assert thread_marks.thread_from_text("Just one post -- with a dash.") is None
    assert thread_marks.thread_from_text("One.\n---\n") is None


def test_directive_lines_set_a_posts_photos_tags_and_topic_and_are_not_words():
    thread = thread_marks.thread_from_text("Hello.\n---\n@photo 2\n@tags #a b\n@topic Economy\nSecond.")
    assert thread["parts"] == ["Hello.", "Second."]
    assert thread["meta"] == [{}, {"images": [1], "hashtags": ["a", "b"], "topic": "Economy"}]


def test_a_bad_directive_is_refused_not_dropped():
    with pytest.raises(ValueError, match="Post 2"):
        thread_marks.thread_from_text("One.\n---\n@photo x\nTwo.")
    with pytest.raises(ValueError, match="Post 2"):
        thread_marks.thread_from_text("One.\n---\n@topic Bad#Topic\nTwo.")


def test_a_photo_the_post_does_not_have_is_named():
    thread = thread_marks.thread_from_text("One.\n---\n@photo 3\nTwo.")
    assert "photo 3" in thread_marks.photo_problem(thread, 1)
    assert thread_marks.photo_problem(thread, 3) is None


def test_a_lone_posts_leftover_directive_is_asked_about():
    assert thread_marks.stray_message("@photo 2\nHello") is not None
    assert thread_marks.stray_message("@Photos from the scene show a crowd.") is None


def _later() -> str:
    return format_local_input(utcnow() + timedelta(days=2))


async def test_compose_turns_dash_lines_into_a_thread(client, session):  # noqa: F811
    response = await client.post(
        "/compose",
        data={"content_type": "custom_text", "platforms": ["bluesky", "facebook"],
              "custom_text": "Opening.\r\n---\r\n@tags #news\r\nClosing.", "scheduled_time": _later()},
    )
    assert response.status_code == 303 and "created" in response.headers["location"]
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert post.content_type == "custom_text"
    assert post.custom_text == "Opening.\n\nClosing."
    assert post.options["thread"]["parts"] == ["Opening.", "Closing."]
    assert post.options["thread"]["meta"] == [{}, {"hashtags": ["news"]}]


async def test_compose_refuses_a_photo_directive_with_no_photo(client, session):  # noqa: F811
    response = await client.post(
        "/compose",
        data={"content_type": "custom_text", "platforms": "bluesky",
              "custom_text": "One.\n---\n@photo 1\nTwo.", "scheduled_time": _later()},
    )
    assert "photo" in response.headers["location"] and "error" in response.headers["location"]
    assert (await session.execute(select(ScheduledPost))).first() is None


async def test_the_edit_page_turns_dash_lines_into_a_thread(client, session):  # noqa: F811
    await client.post(
        "/compose",
        data={"content_type": "custom_text", "platforms": "bluesky", "custom_text": "Plain.",
              "scheduled_time": _later()},
    )
    post_id = (await session.execute(select(ScheduledPost))).scalar_one().id
    await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "A.\n---\nB."},
    )
    await session.rollback()
    post = await session.get(ScheduledPost, post_id, populate_existing=True)
    assert post.options["thread"]["parts"] == ["A.", "B."]
