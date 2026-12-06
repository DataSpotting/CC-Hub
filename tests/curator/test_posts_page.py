"""The Posts page: editing, checking, approving and rejecting drafts."""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from hub.curator import posting
from hub.curator.models import ArticleRating, PublishedPost
from hub.curator.timeutils import format_local_input, utcnow
from tests.curator.conftest import make_article, make_source
from tests.curator.fakes import FakeDroplet

LOCAL = {"origin": "http://127.0.0.1:8001"}


@pytest.fixture
def droplet(monkeypatch, settings):
    """Point the page at a fake droplet, with posting configured."""
    from hub.curator import web

    configured = settings.model_copy(update={
        "droplet_url": "https://droplet.test", "curator_api_token": "tok",
    })
    fake = FakeDroplet()
    monkeypatch.setattr(web, "get_settings", lambda: configured)
    monkeypatch.setattr(web, "make_droplet", lambda: fake.client(configured))
    return fake


async def _draft(session, text="The Fed held rates, according to Reuters.", **fields):
    source = await make_source(session, f"Src {uuid.uuid4().hex[:6]}")
    source.attribution = "Reuters"
    article = await make_article(session, source, fields.pop("title", "Fed holds rates"))
    post = PublishedPost(
        article_id=article.id, idempotency_key=uuid.uuid4().hex, status="draft",
        text=text, hashtags=["Economy"], topic="Economy",
        platforms={"bluesky": {}, "facebook": {"link_placement": "comment"}}, **fields,
    )
    session.add(post)
    await session.commit()
    return post


def form(**overrides):
    data = {
        "text": "The Fed held rates steady, according to Reuters.",
        "hashtags": "#Economy #FederalReserve",
        "topic": "Economy",
        "platforms": ["bluesky", "facebook"],
    }
    data.update(overrides)
    return data


async def fresh(session, post_id):
    return await session.get(PublishedPost, post_id, populate_existing=True)


async def test_drafts_render_escaped(web, session):
    await _draft(session, text='<script>alert("x")</script> according to Reuters',
                 title="<b>Bold</b> headline")
    page = await web.get("/posts")
    assert page.status_code == 200
    assert "<script>alert" not in page.text
    assert "&lt;b&gt;Bold" in page.text
    assert "link in first comment" in page.text  # facebook
    assert "Posting is not set up" in page.text


async def test_approve_wakes_the_droplet_then_posts(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    response = await web.post(f"/posts/{post_id}/approve", data=form(), headers=LOCAL)
    assert response.status_code == 303
    assert "Sending" in response.headers["location"]

    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    assert _sent(droplet)[:3] == ["GET /health", "sleep 10", "POST /api/curator/posts"]
    sent = droplet.submitted[0]
    assert sent["text"] == "The Fed held rates steady, according to Reuters."
    assert sent["hashtags"] == ["Economy", "FederalReserve"]
    post = await fresh(session, post_id)
    assert post.status == "posted"
    assert post.approved_at is not None


async def test_approve_without_posting_configured_keeps_the_draft(web, session):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/approve", data=form(), headers=LOCAL)
    assert "error=" in response.headers["location"]
    assert (await fresh(session, post.id)).status == "draft"


async def test_check_saves_edits_and_shows_each_platform(web, session, droplet):
    droplet.refuse = {"bluesky": "text is 320 characters, limit is 300."}
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/check", data=form(text="Edited, according to Reuters."),
                              headers=LOCAL)
    assert "error=" in response.headers["location"]
    post = await fresh(session, post.id)
    assert post.text == "Edited, according to Reuters."
    assert post.status == "draft"
    page = await web.get("/posts")
    assert "limit is 300" in page.text


async def test_an_empty_edit_is_refused(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/approve", data=form(text="  "), headers=LOCAL)
    assert "error=" in response.headers["location"]
    assert (await fresh(session, post.id)).status == "draft"
    assert droplet.submitted == []


async def test_reject_with_the_tick_records_a_rating(web, session):
    post = await _draft(session)
    await web.post(f"/posts/{post.id}/reject",
                   data={"reason": "Old news", "not_newsworthy": "on"}, headers=LOCAL)
    assert (await fresh(session, post.id)).status == "rejected"
    rating = await session.scalar(select(ArticleRating))
    assert rating.interest == 2
    page = await web.get("/posts?tab=rejected")
    assert "Old news" in page.text


async def test_cross_site_approve_is_refused(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/approve", data=form(),
                              headers={"origin": "https://evil.example"})
    assert response.status_code == 403
    assert (await fresh(session, post.id)).status == "draft"


async def test_draft_a_post_from_the_articles_page(web, session, monkeypatch, droplet, ollama_on):
    from hub.curator import drafting

    class FakeOllama:
        model = "fake"

        def __init__(self, *_):
            pass

        async def chat(self, messages, schema):
            return '{"headline": "h", "text": "Rates held, according to Reuters."}'

    monkeypatch.setattr(drafting, "OllamaClient", FakeOllama)
    source = await make_source(session, "Wire")
    source.attribution = "Reuters"
    article = await make_article(session, source, "Rates held")
    article_id = article.id
    response = await web.post(f"/articles/{article_id}/draft", headers=LOCAL)
    assert "Drafted" in response.headers["location"]
    post = await session.scalar(select(PublishedPost).where(PublishedPost.article_id == article_id))
    assert post.text == "Rates held, according to Reuters."
    again = await web.post(f"/articles/{article_id}/draft", headers=LOCAL)
    assert "already" in again.headers["location"]


async def test_sent_tab_shows_a_failed_link_comment(web, session):
    post = await _draft(session)
    post.status = "posted"
    post.results = {"platforms": {"facebook": {
        "status": "success", "permalink": "https://facebook.test/1",
        "link_comment": "failed: (#200) Permissions error"}}}
    await session.commit()
    page = await web.get("/posts?tab=sent")
    assert "link comment failed, add it by hand" in page.text
    assert "https://facebook.test/1" in page.text


# --- scheduling ---------------------------------------------------------------


async def test_a_draft_offers_the_schedule_picker(web, session):
    await _draft(session)
    page = await web.get("/posts")
    assert 'type="datetime-local" name="scheduled_for"' in page.text
    for label in ("In 1 hour", "Tonight 7pm", "Tomorrow 8am"):
        assert label in page.text


async def test_schedule_with_a_quick_pick(web, session, droplet):
    post = await _draft(session, text="<i>Rates</i> held, according to Reuters.")
    post_id = post.id
    response = await web.post(f"/posts/{post_id}/schedule",
                              data=form(text="<i>Rates</i> held, according to Reuters.",
                                        when="tomorrow"),
                              headers=LOCAL)
    assert response.status_code == 303
    assert "moves+to+Scheduled" in response.headers["location"]

    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    assert _sent(droplet) == ["GET /health", "sleep 10", "POST /api/curator/posts"]
    assert droplet.submitted[0]["scheduled_time"].endswith(":00+00:00")
    post = await fresh(session, post_id)
    assert post.status == "scheduled"
    assert format_local_input(post.scheduled_for).endswith("T08:00")

    page = await web.get("/posts?tab=scheduled")
    assert "Goes out" in page.text
    assert "&lt;i&gt;Rates" in page.text and "<i>Rates" not in page.text
    assert f'action="/posts/{post_id}/reschedule"' in page.text


async def test_schedule_at_an_exact_time(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    picked = format_local_input(utcnow() + timedelta(days=2))
    await web.post(f"/posts/{post_id}/schedule",
                   data=form(when="exact", scheduled_for=picked), headers=LOCAL)
    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    post = await fresh(session, post_id)
    assert post.status == "scheduled"
    assert format_local_input(post.scheduled_for) == picked


async def test_a_past_time_keeps_the_draft_and_its_edits(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    past = format_local_input(utcnow() - timedelta(hours=1))
    response = await web.post(f"/posts/{post_id}/schedule",
                              data=form(text="Edited, according to Reuters.", when="exact",
                                        scheduled_for=past),
                              headers=LOCAL)
    assert "passed" in response.headers["location"]
    post = await fresh(session, post_id)
    assert post.status == "draft"
    assert post.text == "Edited, according to Reuters."
    assert _sent(droplet) == []


async def test_a_missing_time_is_refused(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/schedule", data=form(when="exact"),
                              headers=LOCAL)
    assert "Pick+a+date" in response.headers["location"]
    assert _sent(droplet) == []


async def _schedule(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    await web.post(f"/posts/{post_id}/schedule", data=form(when="tomorrow"), headers=LOCAL)
    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    return post_id


async def test_change_the_time_from_the_scheduled_tab(web, session, droplet):
    post_id = await _schedule(web, session, droplet)
    picked = format_local_input(utcnow() + timedelta(days=3))
    response = await web.post(f"/posts/{post_id}/reschedule",
                              data={"when": "exact", "scheduled_for": picked}, headers=LOCAL)
    assert "Moved+to" in response.headers["location"]
    post = await fresh(session, post_id)
    assert format_local_input(post.scheduled_for) == picked
    assert droplet.calls[-1] == f"POST /api/curator/posts/{post.droplet_post_id}/reschedule"


async def test_cancel_from_the_scheduled_tab_returns_it_to_drafts(web, session, droplet):
    post_id = await _schedule(web, session, droplet)
    response = await web.post(f"/posts/{post_id}/cancel", headers=LOCAL)
    assert "draft+again" in response.headers["location"]
    post = await fresh(session, post_id)
    assert post.status == "draft"
    assert droplet.posts[100]["status"] == "cancelled"
    page = await web.get("/posts")
    assert f'id="p{post_id}"' in page.text


async def test_cross_site_schedule_is_refused(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/schedule", data=form(when="1h"),
                              headers={"origin": "https://evil.example"})
    assert response.status_code == 403
    assert (await fresh(session, post.id)).status == "draft"


# --- Character counts and photos ---

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02"
       b"\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00"
       b"\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def photo(name="shot.png", data=PNG, kind="image/png"):
    return ("images", (name, data, kind))


async def test_each_platform_shows_text_plus_link_against_its_limit(web, session, settings):
    from hub.curator import drafting

    post = await _draft(session)
    article_url = (await fresh(session, post.id)).article.url
    rules = await drafting.platform_rules(session, settings)
    page = await web.get("/posts")
    bluesky = len(post.text) + drafting.link_cost("bluesky", article_url, rules["bluesky"])
    assert f'data-counter="bluesky" data-limit="{rules["bluesky"].limit}"' in page.text
    assert f"{bluesky}/{rules['bluesky'].limit}" in page.text
    # Facebook's link goes in a comment, so it costs nothing there.
    assert drafting.link_cost("facebook", article_url, rules["facebook"]) == 0
    assert "platform-chip" in page.text


async def test_a_pasted_photo_is_kept_and_shown(web, session, media_folder):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/save", data=form(), files=[photo()],
                              headers=LOCAL)
    assert "msg=Saved" in response.headers["location"]
    post = await fresh(session, post.id)
    [entry] = post.images
    assert entry["media_id"] is None and entry["file"].endswith(".png")
    assert (media_folder / entry["file"]).read_bytes() == PNG

    page = await web.get("/posts")
    assert f'/posts/{post.id}/images/{entry["file"]}' in page.text
    image = await web.get(f'/posts/{post.id}/images/{entry["file"]}')
    assert image.status_code == 200 and image.headers["content-type"] == "image/png"


async def test_a_file_that_is_not_an_image_is_refused(web, session, media_folder):
    post = await _draft(session)
    response = await web.post(
        f"/posts/{post.id}/save", data=form(),
        files=[photo("notes.png", b"just some text", "image/png")], headers=LOCAL,
    )
    assert "error=" in response.headers["location"]
    assert (await fresh(session, post.id)).images is None
    assert not media_folder.exists() or not any(media_folder.iterdir())


async def test_no_more_than_four_photos(web, session):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/save", data=form(),
                              files=[photo(f"{i}.png") for i in range(5)], headers=LOCAL)
    assert "at+most+4" in response.headers["location"] or "at%20most%204" in response.headers["location"]
    assert (await fresh(session, post.id)).images is None


async def test_photos_are_served_only_by_their_own_name(web, session):
    post = await _draft(session)
    await web.post(f"/posts/{post.id}/save", data=form(), files=[photo()], headers=LOCAL)
    for name in ("..%2Fcurator.db", "other.png", ".hidden"):
        assert (await web.get(f"/posts/{post.id}/images/{name}")).status_code == 404


async def test_removing_a_photo_keeps_the_other_edits(web, session, media_folder):
    post = await _draft(session)
    await web.post(f"/posts/{post.id}/save", data=form(), files=[photo()], headers=LOCAL)
    name = (await fresh(session, post.id)).images[0]["file"]
    response = await web.post(f"/posts/{post.id}/images/{name}/delete",
                              data=form(text="Rewritten, according to Reuters."), headers=LOCAL)
    assert "Photo+removed" in response.headers["location"]
    post = await fresh(session, post.id)
    assert post.images is None
    assert post.text == "Rewritten, according to Reuters."
    assert not (media_folder / name).exists()


async def test_approving_uploads_the_photo_then_names_it_in_the_post(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    await web.post(f"/posts/{post_id}/approve", data=form(), files=[photo()], headers=LOCAL)
    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    assert droplet.calls.count("POST /api/curator/media") == 1
    assert droplet.submitted[0]["images"] == ["m1.png"]
    assert droplet.media["m1.png"].find(PNG) != -1
    post = await fresh(session, post_id)
    assert post.status == "posted"
    assert post.images[0]["media_id"] == "m1.png"


async def test_a_retry_reuses_uploaded_photos(session, droplet, settings):
    post = await _draft(session)
    configured = settings.model_copy(update={"droplet_url": "https://droplet.test",
                                             "curator_api_token": "tok"})
    client = droplet.client(configured)
    post.images = [{"file": "a.png", "media_id": "m9.png"}]
    droplet.media["m9.png"] = PNG
    await session.commit()
    post = await fresh(session, post.id)

    await posting.with_images(session, client, post, client.validate)

    assert "POST /api/curator/media" not in droplet.calls


async def test_a_photo_the_droplet_lost_is_uploaded_again(session, droplet, settings,
                                                          media_folder):
    post = await _draft(session)
    configured = settings.model_copy(update={"droplet_url": "https://droplet.test",
                                             "curator_api_token": "tok"})
    client = droplet.client(configured)
    media_folder.mkdir(parents=True, exist_ok=True)
    (media_folder / "a.png").write_bytes(PNG)
    # Uploaded long ago; the droplet's housekeeping has since cleared it.
    post.images = [{"file": "a.png", "media_id": "gone.png"}]
    await session.commit()
    post = await fresh(session, post.id)

    submitted = await posting.with_images(session, client, post, client.submit)

    assert submitted.droplet_post_id
    assert droplet.calls.count("POST /api/curator/media") == 1
    assert post.images[0]["media_id"] == "m1.png"


async def test_an_older_droplet_without_photos_leaves_the_post_waiting(web, session, droplet):
    droplet.no_media = True
    post = await _draft(session)
    post_id = post.id
    await web.post(f"/posts/{post_id}/approve", data=form(), files=[photo()], headers=LOCAL)
    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    post = await fresh(session, post_id)
    assert post.status == "approved"
    assert "cannot take photos yet" in post.last_error
    assert droplet.submitted == []


async def test_a_bluesky_card_link_costs_nothing_on_its_chip(web, session, settings):
    from hub.curator import drafting

    await drafting.platform_rules(session, settings, {"platforms": [
        {"name": "bluesky", "max_text_length": 300, "supports_link_card": True},
    ]})
    post = await _draft(session)
    page = await web.get("/posts")
    assert "link as preview card" in page.text
    assert 'data-counter="bluesky" data-limit="300" data-link-cost="0"' in page.text
    assert f"{len(post.text)}/300" in page.text


def _sent(droplet):
    """What was handed to the droplet, without the page's own refresh of the
    platform rules (an ordinary GET it makes at most every few minutes)."""
    return [call for call in droplet.calls if call != "GET /api/curator/platforms"]


async def test_the_page_refreshes_stale_platform_rules_from_the_droplet(web, session, droplet, monkeypatch):
    """Rules cached before the droplet learnt Bluesky's link card counted the
    link inside the post, capping a post near 200 characters until a drafting
    job happened to run."""
    from hub.curator import drafting
    from hub.curator import web as web_module
    from hub.curator.collection import set_state

    await set_state(session, drafting.PLATFORM_RULES_KEY, {"platforms": [
        {"name": "bluesky", "max_text_length": 300, "supports_threads": True},
    ]})
    await session.commit()
    asked = []

    class Fresh:
        async def platforms(self):
            asked.append(1)
            return {"platforms": [{"name": "bluesky", "max_text_length": 300,
                                   "supports_link_card": True, "supports_threads": True}]}

    monkeypatch.setattr(web_module, "make_droplet", lambda: Fresh())
    rules = await web_module._rules(session)
    assert rules["bluesky"].link_placement == "card"
    await web_module._rules(session)
    assert len(asked) == 1, "asked at most once in the window"


async def test_draft_makers_return_their_picture_from_the_posting_apps_origin(web, session, droplet):
    await _draft(session)
    page = (await web.get("/posts")).text.replace("&amp;", "&")
    assert 'id="maker-config" data-origin="https://droplet.test"' in page
    assert "data-maker=\"https://droplet.test/compose?open=meme&return=1" in page
    assert "data-maker=\"https://droplet.test/compose?open=card&return=1" in page
    script = (await web.get("/static/js/posts.js")).text
    # Only the popup this page opened, from the posting app's origin, is heard.
    assert "event.origin !== origin" in script and "event.source !== pending.popup" in script


# --- Trying other models on a draft ------------------------------------------


def _ollama_with(models, replies=None, missing=()):
    """A fake Ollama: a model list, and a draft whose text names the model that wrote it."""
    import json as _json

    tags = {"models": [{"name": n, "size": int(s * 1e9), "details": {"family": f}} for n, s, f in models]}
    asked = []
    loaded = ["stale:7b"]  # what Ollama still has in memory, as it would from earlier work
    events = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=tags)
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": n} for n in loaded]})
        body = _json.loads(request.content)
        if request.url.path == "/api/generate":
            events.append(("unload", body["model"], body.get("keep_alive")))
            loaded[:] = [n for n in loaded if n != body["model"]]
            return httpx.Response(200, json={"done": True})
        events.append(("chat", body["model"], None))
        loaded.append(body["model"])
        asked.append(body["model"])
        if body["model"] in missing:
            return httpx.Response(404, json={"error": "nope"})
        text = f"Rates held by {body['model']}, according to Reuters."
        return httpx.Response(200, json={"message": {"content": _json.dumps({"headline": "h", "text": text})}})

    handler.events = events
    return handler, asked


async def test_installed_models_leave_out_embedding_models(settings):
    from hub.curator import scoring

    handler, _ = _ollama_with([("qwen2.5:14b", 9.0, "qwen2"), ("nomic-embed-text:latest", 0.27, "nomic-bert"),
                               ("llama3.1:8b", 4.9, "llama")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await scoring.installed_models(client, settings)
    assert [(m.name, m.size_gb) for m in found] == [("llama3.1:8b", 4.9), ("qwen2.5:14b", 9.0)]


async def test_a_model_can_be_tried_on_a_draft_without_saving_anything(web, session, droplet, monkeypatch):
    from hub.curator import web as web_module

    post = await _draft(session)
    post_id, before = post.id, post.text
    handler, asked = _ollama_with([("big", 9.0, "qwen2"), ("small", 2.0, "llama")])
    real = httpx.AsyncClient
    monkeypatch.setattr(web_module, "make_web_client", lambda: real(transport=httpx.MockTransport(handler)))

    listing = (await web.get("/api/ollama-models")).json()
    assert [m["name"] for m in listing["models"]] == ["big", "small"]

    answer = await web.post(f"/posts/{post_id}/try-model", headers=LOCAL, data={"model": "big"})
    data = answer.json()
    assert data["model"] == "big" and "big" in data["text"] and data["problems"] == []
    assert data["budget"] > 0 and data["seconds"] >= 0
    assert asked == ["big"]
    # Nothing changed: not the text, not the model that wrote the draft.
    session.expire_all()
    after = await fresh(session, post_id)
    assert (after.text, after.model_version, after.status) == (before, None, "draft")


async def test_trying_a_model_is_refused_when_it_should_be(web, session, droplet, monkeypatch):
    from hub.curator import web as web_module

    handler, asked = _ollama_with([("big", 9.0, "qwen2")], missing={"big"})
    real = httpx.AsyncClient
    monkeypatch.setattr(web_module, "make_web_client", lambda: real(transport=httpx.MockTransport(handler)))
    post = await _draft(session)
    uninstalled = await web.post(f"/posts/{post.id}/try-model", headers=LOCAL, data={"model": "evil; rm"})
    assert uninstalled.status_code == 422 and "not installed" in uninstalled.json()["error"] and asked == []

    # A model Ollama then says it does not have comes back as a message, not a crash.
    gone = await web.post(f"/posts/{post.id}/try-model", headers=LOCAL, data={"model": "big"})
    assert gone.status_code == 200 and "ollama pull big" in gone.json()["error"]

    commentary = await _draft(session, title="Commentary story", kind="commentary")
    assert (await web.post(f"/posts/{commentary.id}/try-model", headers=LOCAL,
                           data={"model": "big"})).status_code == 422
    posted = await _draft(session, title="Posted story")
    posted.status = "posted"
    await session.commit()
    assert (await web.post(f"/posts/{posted.id}/try-model", headers=LOCAL,
                           data={"model": "big"})).status_code == 404


async def test_the_draft_card_offers_the_fold_and_the_script_fills_without_saving(web, session, droplet):
    post = await _draft(session)
    page = (await web.get("/posts")).text
    assert f'data-trial-url="/posts/{post.id}/try-model"' in page and "Try other models" in page
    script = (await web.get("/static/js/posts.js")).text
    assert "Use this one" in script and "not saved yet" in script
    # Model output is untrusted: it only ever goes in through textContent.
    trial = script[script.index("details.model-trial"):]
    assert "innerHTML" not in trial


async def test_the_gpu_is_cleared_before_and_after_each_model_is_tried(web, session, droplet, monkeypatch):
    from hub.curator import web as web_module

    post = await _draft(session)
    handler, _ = _ollama_with([("big", 9.0, "qwen2"), ("small", 2.0, "llama")])
    real = httpx.AsyncClient
    monkeypatch.setattr(web_module, "make_web_client", lambda: real(transport=httpx.MockTransport(handler)))
    for model in ("big", "small"):
        assert (await web.post(f"/posts/{post.id}/try-model", headers=LOCAL, data={"model": model})).status_code == 200
    # Whatever was loaded is unloaded first; the model tried is unloaded as soon as it answers.
    models_in_order = [(kind, name) for kind, name, _ in handler.events]
    assert models_in_order[0] == ("unload", "stale:7b")  # what was loaded before is cleared first
    assert models_in_order.index(("chat", "big")) < models_in_order.index(("unload", "big")) \
        < models_in_order.index(("chat", "small"))
    assert all(keep == 0 for kind, _, keep in handler.events if kind == "unload")
