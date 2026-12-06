"""The Prevent prune tick, the best match kept, shelf life saved, and For you's three views."""

from __future__ import annotations

import math
from array import array
from datetime import timedelta

from sqlalchemy import select

from hub.curator import foryou
from hub.curator.models import Article, ArticleRating, ArticleScore, PublishedPost
from hub.curator.scoring import ScoreReply, save_score
from hub.curator.stories import pack_vector
from hub.curator.timeutils import utcnow
from tests.curator.conftest import NOW, make_article, make_source, mock_client

LOCAL = {"origin": "http://127.0.0.1:8001"}


def unit(*xs: float) -> array:
    norm = math.sqrt(sum(x * x for x in xs))
    return array("f", (x / norm for x in xs))


def no_network(request):
    raise AssertionError(f"No request was expected: {request.url}")


# --- The tick ------------------------------------------------------------------


async def test_the_tick_is_set_and_cleared_from_the_page(web, session):
    source = await make_source(session, "Tick Feed")
    article = await make_article(session, source, "Tick me")
    article_id = article.id

    page = (await web.get("/?days=0")).text
    assert f'action="/articles/{article_id}/keep"' in page and "Prevent prune" in page
    assert "js/articles.js?v=" in page, "the confirmation script, versioned"

    response = await web.post(f"/articles/{article_id}/keep", headers=LOCAL, data={"keep": "1"})
    assert response.status_code == 303 and "Kept+from+pruning" in response.headers["location"]
    assert await session.scalar(select(Article.keep_from_prune).where(Article.id == article_id))
    assert 'data-keep checked' in (await web.get("/?days=0")).text

    await web.post(f"/articles/{article_id}/keep", headers=LOCAL, data={})
    session.expire_all()
    assert not await session.scalar(select(Article.keep_from_prune).where(Article.id == article_id))


async def test_a_story_with_a_post_says_so_instead_of_offering_the_tick(web, session):
    source = await make_source(session, "Posted Feed")
    article = await make_article(session, source, "Has a draft")
    session.add(PublishedPost(article_id=article.id, idempotency_key="keep-draft", status="draft"))
    await session.commit()
    page = (await web.get("/?days=0")).text
    assert "Kept: it has a post." in page
    assert f'action="/articles/{article.id}/keep"' not in page


async def test_ticking_a_missing_article_is_a_message(web):
    response = await web.post("/articles/999999/keep", headers=LOCAL, data={"keep": "1"})
    assert "no+longer+exists" in response.headers["location"]


# --- Shelf life and the best match ------------------------------------------------


async def test_a_score_saves_its_shelf_life(session):
    source = await make_source(session, "Shelf Feed")
    article = await make_article(session, source, "Study finds")
    await save_score(session, article, ScoreReply(4, None, "", "lasting"), topics_by_name={},
                     trends=[], model_version="m", now=NOW, source_reliability=0.8)
    await session.commit()
    assert await session.scalar(
        select(ArticleScore.shelf_life).where(ArticleScore.article_id == article.id)) == "lasting"


async def _liked(session, source, count=foryou.MIN_RATINGS):
    for i in range(count):
        a = await make_article(session, source, f"Liked {i}", fetched_at=NOW - timedelta(days=40))
        a.title_embedding = pack_vector(unit(1, 0, 0.02 * i))
        session.add(ArticleRating(article_id=a.id, interest=5, factuality=3,
                                  created_at=NOW - timedelta(days=40)))
    await session.commit()


async def _embedded(session, source, title, vector, **fields):
    article = await make_article(session, source, title, **fields)
    article.title_embedding = pack_vector(vector)
    await session.commit()
    return article.id


async def test_a_best_match_only_rises_and_outlives_the_week(session, settings):
    source = await make_source(session, "Best Feed")
    await _liked(session, source)
    story = await _embedded(session, source, "Strong match", unit(1, 0.1, 0))
    await _embedded(session, source, "Unrelated", unit(0, 1, 0))
    async with mock_client(no_network) as client:
        await foryou.refresh(session, client, settings, now=NOW)
        best = await session.scalar(select(Article.for_you_best).where(Article.id == story))
        assert best == 100.0
        # Something closer arrives: this story's live match drops, its best does not.
        await _embedded(session, source, "Even closer", unit(1, 0.01, 0))
        await foryou.refresh(session, client, settings, now=NOW)
        live, kept = (await session.execute(
            select(Article.for_you, Article.for_you_best).where(Article.id == story))).one()
        assert live < 100.0 and kept == 100.0
        # A week on, it leaves the ranking; the best match stays.
        await foryou.refresh(session, client, settings, now=NOW + timedelta(days=8))
        live, kept = (await session.execute(
            select(Article.for_you, Article.for_you_best).where(Article.id == story))).one()
    assert live is None and kept == 100.0


# --- The three views --------------------------------------------------------------


async def _view_fixture(session):
    # By the real clock: the views split "this week" from "older" by it.
    now = utcnow()
    source = await make_source(session, "Views Feed")
    recent = await make_article(session, source, "This week's pick", fetched_at=now)
    recent.for_you, recent.for_you_best = 90.0, 90.0
    older = await make_article(session, source, "Two weeks old pick", fetched_at=now - timedelta(days=14))
    older.for_you_best = 85.0
    weak = await make_article(session, source, "Two weeks old, weak", fetched_at=now - timedelta(days=14))
    weak.for_you_best = 40.0
    lasting = await make_article(session, source, "Old lasting study", fetched_at=now - timedelta(days=60))
    lasting.for_you_best = 80.0
    rated = await make_article(session, source, "Old pick you rated", fetched_at=now - timedelta(days=14))
    rated.for_you_best = 95.0
    await session.commit()
    session.add_all([
        ArticleScore(article_id=lasting.id, relevance=4, combined_score=70, shelf_life="lasting", scored_at=NOW),
        ArticleRating(article_id=rated.id, interest=4, factuality=3, created_at=NOW),
    ])
    await session.commit()
    return {name: a.id for name, a in
            [("recent", recent), ("older", older), ("weak", weak), ("lasting", lasting), ("rated", rated)]}


def _shown(page, ids):
    return {name for name, i in ids.items() if f'id="a{i}"' in page}


async def test_each_view_lists_its_own_stories(web, session):
    ids = await _view_fixture(session)
    recent = (await web.get("/?feed=for-you&days=0")).text
    older = (await web.get("/?feed=for-you&view=older")).text
    timeless = (await web.get("/?feed=for-you&view=timeless")).text

    assert _shown(recent, ids) == {"recent"}
    # Older and Timeless look at all time by default; neither lists what you rated.
    assert _shown(older, ids) == {"older", "lasting"}
    assert _shown(timeless, ids) == {"lasting"}
    assert 'class="score-label">best match' in older
    assert '<a href="/?feed=for-you&view=older" class="active">Older than 7 days</a>' in older
    assert 'name="view" value="timeless"' in timeless, "filters keep the view"
    assert ">lasting</span>" in timeless
