"""A/B tests from a draft: the twin, the rewrite, the hand-off note and scheduling the pair."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import httpx
import pytest

from hub.curator import ab, media, posting
from hub.curator.models import PublishedPost
from hub.curator.posting import EditRejected
from hub.curator.timeutils import format_local_input, utcnow
from tests.curator.conftest import make_article, make_source
from tests.curator.fakes import FakeDroplet

LOCAL = {"origin": "http://127.0.0.1:8001"}
TEXT = "Austin rents rose 4.5% in October, according to KUT."


def _photo(name=None) -> dict:
    folder = media.media_dir()
    folder.mkdir(parents=True, exist_ok=True)
    name = name or f"{uuid.uuid4().hex}.jpg"
    (folder / name).write_bytes(b"\xff\xd8\xff\xe0 fake jpeg")
    return {"file": name, "media_id": "m-1"}


async def _draft(session, text=TEXT, **fields):
    source = await make_source(session, f"Src {uuid.uuid4().hex[:6]}")
    source.attribution = "KUT"
    article = await make_article(session, source, "Austin rents rise", url=f"https://kut.org/{uuid.uuid4().hex}")
    defaults = {"hashtags": ["Austin"], "topic": "Housing", "platforms": {"bluesky": {}}, "status": "draft"}
    post = PublishedPost(article_id=article.id, idempotency_key=uuid.uuid4().hex,
                         text=text, **{**defaults, **fields})
    session.add(post)
    await session.commit()
    return post


class FakeOllama:
    model = "gemma3:12b"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    async def chat(self, messages, schema):
        self.seen.append(list(messages))
        return json.dumps({"text": self.replies.pop(0)})


# --- the twin ------------------------------------------------------------------------------


async def test_a_photo_test_makes_a_without_the_photo(session):
    post = await _draft(session, images=[_photo()])
    twin = await ab.make_twin(session, post, change="photo", expectation="The photo wins")
    await session.commit()
    assert twin.images is None and twin.text == post.text and twin.idempotency_key != post.idempotency_key
    assert post.ab["label"] == "B" and twin.ab["label"] == "A"
    assert post.ab["ref"] == twin.ab["ref"] and post.ab["twin_id"] == twin.id and twin.ab["twin_id"] == post.id
    assert (post.ab["description"], twin.ab["description"]) == ("with the photo", "no photo")
    assert twin.ab["expectation"] == "The photo wins" and twin.status == "draft"


async def test_a_hashtag_test_copies_the_photos_and_drops_the_tags(session):
    post = await _draft(session, images=[_photo()], text="Rents up\n---\n@tags #Rent\nMore, according to KUT.")
    twin = await ab.make_twin(session, post, change="hashtags")
    assert twin.hashtags == [] and "@tags" not in twin.text and "More, according to KUT." in twin.text
    (mine,), (theirs,) = post.images, twin.images
    assert mine["file"] != theirs["file"] and theirs["media_id"] is None
    assert media.path_of(theirs["file"]) is not None


async def test_a_wording_test_has_the_model_write_b(session):
    post = await _draft(session)
    good = "Did your rent go up? Austin rents rose 4.5% in October, according to KUT."
    model = FakeOllama(good)
    twin = await ab.make_twin(session, post, change="wording", style="question", ollama=model, text_limit=300)
    assert twin.text == good and twin.model_version == "gemma3:12b"
    assert post.ab["label"] == "A" and twin.ab["label"] == "B"
    assert twin.ab["description"] == "new wording: as a question (written by gemma3:12b)"
    assert "300 characters" in model.seen[0][0]["content"]


async def test_a_rewrite_that_loses_a_fact_gets_one_more_try_then_a_refusal(session):
    post = await _draft(session)
    model = FakeOllama("Austin rents rose a lot!", "Rents in Austin: up 4.5% in October, according to KUT.")
    twin = await ab.make_twin(session, post, change="wording", style="number", ollama=model)
    assert "4.5%" in twin.text and "dropped numbers 4.5%" in model.seen[1][-1]["content"]

    other = await _draft(session)
    with pytest.raises(EditRejected, match="could not keep to the rules"):
        await ab.make_twin(session, other, change="wording", style="shorter",
                           ollama=FakeOllama("Rents up.", "Rents up again."))


@pytest.mark.parametrize("fields,change,message", [
    ({"platforms": {"bluesky": {}, "mastodon": {}}}, "photo", "exactly one platform"),
    ({"status": "approved"}, "photo", "Only a draft"),
    ({}, "photo", "Attach the photo"),
    ({"hashtags": []}, "hashtags", "Add the hashtags"),
    ({"text": "One\n---\nTwo"}, "wording", "single post"),
    ({}, "nonsense", "Pick what the test changes"),
])
async def test_a_twin_that_cannot_be_made_is_refused(session, fields, change, message):
    post = await _draft(session, **fields)
    with pytest.raises(EditRejected, match=message):
        await ab.make_twin(session, post, change=change, ollama=FakeOllama("x"))


async def test_a_post_is_one_version_of_one_test(session):
    post = await _draft(session, images=[_photo()])
    await ab.make_twin(session, post, change="photo")
    with pytest.raises(EditRejected, match="already one version"):
        await ab.make_twin(session, post, change="photo")


async def test_the_hand_off_names_the_test(session):
    post = await _draft(session, images=[_photo()])
    twin = await ab.make_twin(session, post, change="meme", name="Meme or not: rents")
    await session.commit()
    twin = await session.get(PublishedPost, twin.id, populate_existing=True)
    note = posting.payload_for(twin)["ab"]
    assert note == {"ref": post.ab["ref"], "label": "A", "change": "meme", "name": "Meme or not: rents",
                    "description": "no meme", "expectation": None}
    plain = await _draft(session)
    plain = await session.get(PublishedPost, plain.id, populate_existing=True)
    assert "ab" not in posting.payload_for(plain)


async def test_the_first_slot_alternates_from_pair_to_pair(session):
    at = utcnow() + timedelta(days=1)
    first = await ab.pair_times(session, at, 4)
    second = await ab.pair_times(session, at, 4)
    assert first == {"A": at, "B": at + timedelta(hours=4)}
    assert second == {"A": at + timedelta(hours=4), "B": at}
    assert (await ab.pair_times(session, at, 500))["B"] == at + timedelta(hours=ab.MAX_GAP_HOURS)


# --- the page --------------------------------------------------------------------------------


@pytest.fixture
def droplet(monkeypatch, settings):
    from hub.curator import web

    configured = settings.model_copy(update={"droplet_url": "https://droplet.test", "curator_api_token": "tok"})
    fake = FakeDroplet()
    monkeypatch.setattr(web, "get_settings", lambda: configured)
    monkeypatch.setattr(web, "make_droplet", lambda: fake.client(configured))
    return fake


def _form(**overrides):
    return {"text": TEXT, "hashtags": "#Austin", "topic": "Housing", "platforms": ["bluesky"], **overrides}


async def test_making_and_scheduling_a_pair_from_the_page(web, session, droplet):
    from hub.curator.web import app

    post = await _draft(session, images=[_photo()])
    post_id = post.id
    page = (await web.get("/posts")).text
    assert f'formaction="/posts/{post_id}/ab"' in page and "Make an A/B test" in page

    made = await web.post(f"/posts/{post_id}/ab", headers=LOCAL,
                          data=_form(ab_change="photo", ab_expectation="The photo wins"))
    assert made.status_code == 303 and "Made+version+A" in made.headers["location"]
    session.expire_all()
    post = await session.get(PublishedPost, post_id)
    twin_id = post.ab["twin_id"]
    page = (await web.get("/posts")).text
    assert f'formaction="/posts/{twin_id}/ab/schedule"' in page and "this is version A" in page

    picked = format_local_input(utcnow() + timedelta(days=2))
    sent = await web.post(f"/posts/{post_id}/ab/schedule", headers=LOCAL,
                          data=_form(when="exact", scheduled_for=picked, ab_gap_hours="3"))
    assert sent.status_code == 303 and "Handing+both" in sent.headers["location"]
    await posting.wait_for(app.state.send_tasks)
    notes = {s["ab"]["label"]: s for s in droplet.submitted}
    assert set(notes) == {"A", "B"} and notes["A"]["ab"]["ref"] == notes["B"]["ab"]["ref"]
    assert "images" not in notes["A"] and notes["B"]["images"]
    session.expire_all()
    a, b = await session.get(PublishedPost, twin_id), await session.get(PublishedPost, post_id)
    assert b.scheduled_for - a.scheduled_for == timedelta(hours=3), "the first pair puts A first"
    assert format_local_input(a.scheduled_for) == picked


async def test_a_wording_twin_from_the_page_needs_ollama(web, session, monkeypatch):
    post = await _draft(session)
    refused = await web.post(f"/posts/{post.id}/ab", headers=LOCAL,
                             data=_form(ab_change="wording", ab_style="question"))
    assert "not+answering" in refused.headers["location"]


async def test_a_wording_twin_from_the_page(web, session, monkeypatch, ollama_on):
    from hub.curator import web as web_module

    good = "Did your rent go up? Austin rents rose 4.5% in October, according to KUT."

    def handler(request):
        return httpx.Response(200, json={"message": {"content": json.dumps({"text": good})}})

    real = httpx.AsyncClient
    monkeypatch.setattr(web_module.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    post = await _draft(session)
    post_id = post.id
    made = await web.post(f"/posts/{post_id}/ab", headers=LOCAL, data=_form(ab_change="wording", ab_style="question"))
    assert "Made+version+B" in made.headers["location"], made.headers["location"]
    session.expire_all()
    twin = await session.get(PublishedPost, (await session.get(PublishedPost, post_id)).ab["twin_id"])
    assert twin.text == good


async def test_a_pair_is_not_scheduled_when_its_twin_is_not_ready(web, session, droplet):
    post = await _draft(session, images=[_photo()])
    twin = await ab.make_twin(session, post, change="photo")
    twin.platforms = {"instagram": {}}  # Instagram takes nothing without a photo
    await session.commit()
    post_id = post.id
    picked = format_local_input(utcnow() + timedelta(days=2))
    answer = await web.post(f"/posts/{post_id}/ab/schedule", headers=LOCAL,
                            data=_form(when="exact", scheduled_for=picked))
    assert "error" in answer.headers["location"]
    assert droplet.submitted == []
