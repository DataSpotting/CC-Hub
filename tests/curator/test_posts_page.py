"""The Posts page: editing, checking, approving and rejecting drafts."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from curator import posting
from curator.models import ArticleRating, PublishedPost
from curator.tests.conftest import make_article, make_source
from curator.tests.fakes import FakeDroplet
from curator.timeutils import format_local_input, utcnow

LOCAL = {"origin": "http://127.0.0.1:8001"}


@pytest.fixture
def droplet(monkeypatch, settings):
    """Point the page at a fake droplet, with posting configured."""
    from curator import web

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

    from curator.web import app

    await posting.wait_for(app.state.send_tasks)
    assert droplet.calls[:3] == ["GET /health", "sleep 10", "POST /api/curator/posts"]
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


async def test_draft_a_post_from_the_articles_page(web, session, monkeypatch, droplet):
    from curator import web as web_module

    class FakeOllama:
        model = "fake"

        def __init__(self, *_):
            pass

        async def chat(self, messages, schema):
            return '{"headline": "h", "text": "Rates held, according to Reuters."}'

    monkeypatch.setattr(web_module, "OllamaClient", FakeOllama)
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

    from curator.web import app

    await posting.wait_for(app.state.send_tasks)
    assert droplet.calls == ["GET /health", "sleep 10", "POST /api/curator/posts"]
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
    from curator.web import app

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
    assert droplet.calls == []


async def test_a_missing_time_is_refused(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/schedule", data=form(when="exact"),
                              headers=LOCAL)
    assert "Pick+a+date" in response.headers["location"]
    assert droplet.calls == []


async def _schedule(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    await web.post(f"/posts/{post_id}/schedule", data=form(when="tomorrow"), headers=LOCAL)
    from curator.web import app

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
