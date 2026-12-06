"""What kind of post something is: one answer for every list."""

from __future__ import annotations

from types import SimpleNamespace

from hub.posting.services import post_kinds as pk


def test_each_content_type_has_a_plain_label():
    assert pk.post_kind("quote").label == "Quote (text)"
    assert pk.post_kind("quote_image").label == "Quote card"
    assert pk.post_kind("custom_text").label == "Text post"
    assert pk.post_kind("news_link").label == "News link"
    assert pk.post_kind("image").label == "Photo post"
    assert pk.post_kind("custom_card").label == "Own-photo card"
    assert pk.post_kind("video").label == "Video"


def test_a_thread_is_a_thread_and_a_photo_changes_a_text_post():
    assert pk.post_kind("custom_text", thread=True).key == "thread"
    assert pk.post_kind("news_link", thread=True).key == "thread"
    assert pk.post_kind("custom_text", images=2).label == "Text + photo"
    assert pk.post_kind("quote", images=1).label == "Quote + photo"
    # A card already is a picture, and a thread flag on a quote card means nothing.
    assert pk.post_kind("quote_image", images=1, thread=True).key == "quote_image"


def test_a_post_the_app_did_not_send_is_labelled_as_such():
    assert pk.post_kind(None, origin="manual").label == "Posted outside the app"
    assert pk.post_kind("quote", origin="manual").key == pk.OUTSIDE
    assert pk.post_kind(None).key == pk.OUTSIDE


def test_an_unknown_type_shows_its_own_name_rather_than_failing():
    assert pk.post_kind("hologram_post").label == "Hologram post"


def test_thread_progress_is_read_from_both_places_it_is_saved():
    assert pk.thread_in_extra({"response": {"thread": {"posts": [1, 2, 3]}}})
    assert pk.thread_in_extra({"thread": {"total": 4, "sent": 2}})
    assert not pk.thread_in_extra({"response": {"thread": {"posts": [1]}}})
    assert not pk.thread_in_extra({"response": "text"})
    assert not pk.thread_in_extra(None)


def test_queued_and_sent_rows_are_classified_from_their_own_fields():
    queued = SimpleNamespace(content_type="custom_text", options={"thread": {"parts": ["a", "b"]}})
    assert pk.kind_of_scheduled(queued).key == "thread"
    with_photo = SimpleNamespace(content_type="custom_text", options={"image_paths": ["x.jpg"]})
    assert pk.kind_of_scheduled(with_photo).key == "text_photo"
    sent = SimpleNamespace(content_type="quote", image_count=0, origin="system", extra=None)
    assert pk.kind_of_published(sent).key == "quote"
    found = SimpleNamespace(content_type=None, image_count=0, origin="manual", extra=None)
    assert pk.kind_of_published(found).key == pk.OUTSIDE


def test_a_threads_texts_and_ids_come_from_where_they_are_saved():
    extra = {
        "thread": {"sent": 2, "total": 3, "ids": ["a", "b"], "error": None},
        "response": {"thread": {"posts": ["one", "two", "three"], "ids": ["a"]}},
    }
    assert pk.thread_ids(extra) == ["a", "b"]                      # extra.thread is rewritten after every reply
    assert pk.thread_texts(extra) == ["one", "two"]                # a post that never went out is not part of it
    only_first = {"response": {"thread": {"posts": ["one", "two"], "ids": ["a"]}}}
    assert pk.thread_ids(only_first) == ["a"] and pk.thread_texts(only_first) is None   # one sent post is just that post


def test_thread_readers_never_raise_on_what_is_not_a_thread():
    for extra in (None, {}, {"response": "text"}, {"response": {"thread": "x"}}, {"thread": {"ids": "nope"}}, {"response": {"thread": {"posts": ["only"]}}}):
        assert pk.thread_texts(extra) is None
        assert isinstance(pk.thread_ids(extra), list)
