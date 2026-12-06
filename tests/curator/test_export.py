"""The read-only export the metrics app pulls: each handed-over post with its story's context."""
from __future__ import annotations

from datetime import timedelta

import pytest

from hub.curator import auth, export
from hub.curator import web as web_module
from hub.curator.models import ArticleRating, ArticleScore, PublishedPost
from tests.curator.conftest import NOW, make_article, make_rated_source

TOKEN = "metrics-export-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def configured(settings, monkeypatch):
    """The export on, and the page behind a login as on the home server."""
    on = settings.model_copy(update={
        "metrics_api_token": TOKEN, "curator_password_hash": auth.hash_password("pw-0123456789"),
        "curator_session_secret": "s" * 40, "curator_allowed_hosts": "192.168.1.208:8001"})
    monkeypatch.setattr(web_module, "get_settings", lambda: on)
    monkeypatch.setattr(export, "get_settings", lambda: on)
    return on


async def _story(session, *, rated=True, edited=False, droplet_id=41, kind=None, key="k1"):
    source = await make_rated_source(session, f"AP Wire {key}", reliability=0.85)
    source.attribution = "AP"
    article = await make_article(session, source, f"Rail strike vote set {key}", fetched_at=NOW - timedelta(hours=8))
    article.published_at = NOW - timedelta(hours=6)
    session.add(ArticleScore(article_id=article.id, relevance=4, trend_boost=0.5, combined_score=71.234,
                             shelf_life="news", model_version="m", scored_at=NOW))
    if rated:
        session.add_all([
            ArticleRating(article_id=article.id, interest=3, factuality=4, reasons=["old reason"], created_at=NOW - timedelta(days=2)),
            ArticleRating(article_id=article.id, interest=5, factuality=5, reasons=["important", "local"], created_at=NOW),
        ])
    post = PublishedPost(article_id=article.id, idempotency_key=key, status="sent", droplet_post_id=droplet_id, kind=kind,
                         body="The model's words.", text="My words." if edited else "The model's words.",
                         model_version="llama", approved_at=NOW - timedelta(hours=1), posted_at=NOW)
    session.add(post)
    await session.commit()
    return post


async def test_off_without_a_token_and_refused_with_a_wrong_one(web, settings, monkeypatch):
    monkeypatch.setattr(export, "get_settings", lambda: settings)
    assert (await web.get("/api/export/posts", headers=AUTH)).status_code == 503
    monkeypatch.setattr(export, "get_settings", lambda: settings.model_copy(update={"metrics_api_token": TOKEN}))
    assert (await web.get("/api/export/posts")).status_code == 401
    assert (await web.get("/api/export/posts", headers={"Authorization": "Bearer nope"})).status_code == 401
    assert (await web.get("/api/export/ping", headers=AUTH)).json() == {"ok": True}


async def test_a_post_carries_your_rating_the_outlet_and_the_story(web, session, configured):
    await _story(session, edited=True)
    body = (await web.get("/api/export/posts", headers=AUTH)).json()
    assert body["more"] is False and len(body["items"]) == 1
    item = body["items"][0]
    assert item["droplet_post_id"] == 41 and item["kind"] == "article" and item["edited"] is True
    assert item["outlet"] == "AP" and item["outlet_band"] == "high" and item["outlet_reliability"] == 0.85
    assert item["score"] == 71.23 and item["relevance"] == 4 and item["shelf_life"] == "news"
    assert item["hours_to_post"] == 6.0  # from the story's own time to the post
    assert item["rating"] == {"interest": 5, "factuality": 5, "reasons": ["important", "local"],
                              "rated_at": NOW.isoformat() + "+00:00"}  # the newest rating only


async def test_only_posts_the_posting_app_has_are_listed_and_pages_follow_the_id(web, session, configured):
    await _story(session, droplet_id=None, key="draft")
    await _story(session, rated=False, droplet_id=42, kind="summary", key="k2")
    await _story(session, droplet_id=43, key="k3")
    first = (await web.get("/api/export/posts?limit=1", headers=AUTH)).json()
    assert [i["droplet_post_id"] for i in first["items"]] == [42] and first["more"] is True
    assert first["items"][0]["rating"] is None and first["items"][0]["kind"] == "summary" and first["items"][0]["edited"] is False
    rest = (await web.get(f"/api/export/posts?after_id={first['next_after_id']}", headers=AUTH)).json()
    assert [i["droplet_post_id"] for i in rest["items"]] == [43] and rest["more"] is False


async def test_the_metrics_app_may_call_it_by_its_docker_name_but_only_with_the_token(web, session, configured):
    await _story(session)
    inside = {"Host": "curator:8001"}
    assert (await web.get("/api/export/posts", headers={**inside, **AUTH})).status_code == 200
    assert (await web.get("/api/export/posts", headers=inside)).status_code == 403  # the Host guard, as for any page
    assert (await web.get("/posts", headers={**inside, **AUTH})).status_code == 403  # the token opens the export only
    assert (await web.get("/posts", headers=AUTH)).status_code == 303  # and is not a login
