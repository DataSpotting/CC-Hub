"""The "For you" feed: ranking by resemblance to what the operator liked."""

from __future__ import annotations

import json
import math
from array import array
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from hub.curator import foryou
from hub.curator.collection import get_state
from hub.curator.models import Article, ArticleRating, PublishedPost
from hub.curator.stories import pack_vector
from tests.curator.conftest import NOW, make_article, make_source, mock_client


def unit(*xs: float) -> array:
    norm = math.sqrt(sum(x * x for x in xs))
    return array("f", (x / norm for x in xs))


def no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"No request was expected: {request.url}")


async def _article(session, source, title, vector=None, *, interest=None, when=NOW, fetched=NOW):
    article = await make_article(session, source, title, fetched_at=fetched)
    if vector is not None:
        article.title_embedding = pack_vector(vector)
    if interest is not None:
        session.add(ArticleRating(article_id=article.id, interest=interest, factuality=3, created_at=when))
    await session.commit()
    return article.id


async def _liked_history(session, source, count=foryou.MIN_RATINGS):
    """Ratings of stories about one thing (the first axis), all liked."""
    return [
        await _article(session, source, f"Liked story {i}", unit(1, 0, 0.02 * i), interest=5,
                       when=NOW - timedelta(days=30), fetched=NOW - timedelta(days=30))
        for i in range(count)
    ]


async def _for_you(session, article_id):
    return await session.scalar(select(Article.for_you).where(Article.id == article_id))


# --- The arithmetic ------------------------------------------------------------


def test_a_centroid_is_the_weighted_direction_as_a_unit_vector():
    c = foryou.centroid([(unit(1, 0, 0), 3.0), (unit(0, 1, 0), 1.0)])
    assert math.isclose(math.sqrt(sum(x * x for x in c)), 1.0, rel_tol=1e-5)
    assert c[0] > c[1] > 0
    assert foryou.centroid([]) is None


def test_a_rating_counts_half_after_the_half_life():
    assert math.isclose(foryou.recency(NOW - timedelta(days=foryou.HALF_LIFE_DAYS), NOW), 0.5)
    assert foryou.recency(NOW, NOW) == 1.0


def test_places_run_0_to_100_and_ties_share_one():
    assert foryou.percentiles([3.0, 1.0, 2.0]) == [100.0, 0.0, 50.0]
    tied = foryou.percentiles([1.0, 5.0, 5.0])
    assert tied[1] == tied[2] and tied[0] == 0.0
    assert foryou.percentiles([7.0]) == [100.0] and foryou.percentiles([]) == []


def _rated(vector, interest):
    return foryou._Item(0, "", vector, interest, NOW)


def test_likes_alone_rank_a_similar_story_above_an_unrelated_one():
    taste = foryou.build_taste([_rated(unit(1, 0, 0), 5), _rated(unit(1, 0.1, 0), 4)],
                               [unit(1, 0, 0), unit(0, 1, 0), unit(0, 0, 1)], NOW)
    assert taste.disliked is None
    assert foryou.taste_score(unit(1, 0.05, 0), taste) > foryou.taste_score(unit(0, 1, 0), taste)


def test_a_dislike_pulls_similar_stories_down():
    likes = [_rated(unit(1, 0, 0), 5)]
    near_dislike, clear_of_it = unit(1, 0, 1), unit(1, 1, 0)
    before = foryou.build_taste(likes, [], NOW)
    assert math.isclose(foryou.taste_score(near_dislike, before),
                        foryou.taste_score(clear_of_it, before), rel_tol=1e-5)
    after = foryou.build_taste([*likes, _rated(unit(0, 0, 1), 1)], [], NOW)
    assert foryou.taste_score(near_dislike, after) < foryou.taste_score(clear_of_it, after)


def test_a_three_says_nothing_either_way():
    taste = foryou.build_taste([_rated(unit(1, 0, 0), 5), _rated(unit(0, 1, 0), 3)], [], NOW)
    assert (taste.liked_count, taste.disliked_count) == (1, 0)


# --- Refreshing the feed ---------------------------------------------------------


async def test_too_few_ratings_leave_the_feed_cold(session, settings):
    source = await make_source(session, "Cold Feed")
    await _liked_history(session, source, count=foryou.MIN_RATINGS - 1)
    story = await _article(session, source, "This week", unit(1, 0, 0))

    async with mock_client(no_network) as client:
        report = await foryou.refresh(session, client, settings, now=NOW)

    assert (report.state, report.needed) == ("cold", 1)
    assert await _for_you(session, story) is None
    assert (await get_state(session, foryou.STATUS_KEY))["state"] == "cold"


async def test_ratings_without_a_like_are_still_cold(session, settings):
    source = await make_source(session, "Only middling")
    for i in range(foryou.MIN_RATINGS):
        await _article(session, source, f"Middling {i}", unit(1, 0, 0.01 * i), interest=3)
    async with mock_client(no_network) as client:
        report = await foryou.refresh(session, client, settings, now=NOW)
    assert report.state == "cold" and report.needed >= 1


async def test_the_feed_ranks_what_resembles_your_likes_first(session, settings):
    source = await make_source(session, "Ranked Feed")
    liked = await _liked_history(session, source)
    close = await _article(session, source, "Close to your likes", unit(1, 0.1, 0))
    far = await _article(session, source, "Nothing like them", unit(0, 1, 0))
    rated = await _article(session, source, "Rated this week", unit(1, 0, 0), interest=4)
    posted = await _article(session, source, "Posted this week", unit(1, 0, 0))
    old = await _article(session, source, "Too old for the feed", unit(1, 0, 0),
                         fetched=NOW - timedelta(days=foryou.POOL_DAYS + 1))
    session.add(PublishedPost(article_id=posted, idempotency_key="fy-posted", status="posted"))
    await session.commit()

    async with mock_client(no_network) as client:
        report = await foryou.refresh(session, client, settings, now=NOW)

    assert report.state == "ready" and report.ranked == 2
    assert await _for_you(session, close) > await _for_you(session, far)
    for left_out in (rated, posted, old):
        assert await _for_you(session, left_out) is None
    because = await session.scalar(select(Article.for_you_because).where(Article.id == close))
    assert because in liked
    # No "because you liked" for a story at the bottom: nothing it resembles.
    assert await session.scalar(select(Article.for_you_because).where(Article.id == far)) is None


async def test_the_newest_rating_is_the_one_that_counts(session, settings):
    source = await make_source(session, "Changed mind")
    await _liked_history(session, source)
    turned = await _article(session, source, "Liked, then not", unit(0, 0, 1), interest=5,
                            when=NOW - timedelta(days=5))
    session.add(ArticleRating(article_id=turned, interest=1, factuality=3, created_at=NOW))
    await session.commit()
    async with mock_client(no_network) as client:
        report = await foryou.refresh(session, client, settings, now=NOW)
    assert report.disliked == 1


async def test_headlines_without_an_embedding_are_embedded_and_no_chat_is_asked(session, settings):
    source = await make_source(session, "Embed Feed")
    await _liked_history(session, source)
    missing = await _article(session, source, "Needs an embedding")
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        texts = json.loads(request.content)["input"]
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0, 0.0] for _ in texts]})

    async with mock_client(handler) as client:
        report = await foryou.refresh(session, client, settings, now=NOW)

    assert paths == ["/api/embed"], "embeddings only: ranking asks the chat model nothing"
    assert report.embedded == 1 and report.state == "ready"
    assert await session.scalar(select(Article.title_embedding).where(Article.id == missing))


async def test_without_ollama_it_ranks_what_is_already_embedded(session, settings):
    source = await make_source(session, "Offline Feed")
    await _liked_history(session, source)
    ready = await _article(session, source, "Already embedded", unit(1, 0, 0))
    await _article(session, source, "Not embedded")

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    async with mock_client(down) as client:
        report = await foryou.refresh(session, client, settings, now=NOW)

    assert report.state == "ready" and report.ranked == 1 and report.note
    assert await _for_you(session, ready) is not None


async def test_last_runs_matches_are_cleared(session, settings):
    source = await make_source(session, "Clearing Feed")
    await _liked_history(session, source)
    story = await _article(session, source, "Ranked then rated", unit(1, 0, 0))
    async with mock_client(no_network) as client:
        await foryou.refresh(session, client, settings, now=NOW)
        assert await _for_you(session, story) is not None
        session.add(ArticleRating(article_id=story, interest=5, factuality=3, created_at=NOW))
        await session.commit()
        await foryou.refresh(session, client, settings, now=NOW)
    assert await _for_you(session, story) is None


# --- The accuracy report ------------------------------------------------------


async def test_the_report_finds_held_out_likes_and_writes_nothing(session, settings):
    source = await make_source(session, "Report Feed")
    await _liked_history(session, source)
    for i in range(10):
        await _article(session, source, f"Other news {i}", unit(0, 1, 0.1 * i))
    before = await session.scalar(select(func.count()).where(Article.for_you.is_not(None)))

    result = await foryou.evaluate(session, now=NOW)

    assert result.held_out == 4 and result.trained_on == foryou.MIN_RATINGS - 4
    assert result.median > 50
    after = await session.scalar(select(func.count()).where(Article.for_you.is_not(None)))
    assert before == after == 0


async def test_the_report_needs_some_likes(session):
    source = await make_source(session, "Few likes")
    await _liked_history(session, source, count=foryou.MIN_LIKED_FOR_REPORT - 1)
    result = await foryou.evaluate(session, now=NOW)
    assert result.note and result.median is None


# --- The page ------------------------------------------------------------------


async def test_the_page_shows_both_scores_and_why(web, session, settings):
    source = await make_source(session, "Page Feed FY")
    await _liked_history(session, source)
    close = await _article(session, source, "Close story for the page", unit(1, 0.1, 0))
    far = await _article(session, source, "Far story for the page", unit(0, 1, 0))
    async with mock_client(no_network) as client:
        await foryou.refresh(session, client, settings, now=NOW)

    page = (await web.get("/?feed=for-you&days=0")).text
    assert "<h1>For you</h1>" in page
    assert page.index(f'id="a{close}"') < page.index(f'id="a{far}"')
    assert page.count('class="score-label">for you') == 2
    assert page.count('class="score-label">score') == 2
    assert "Because you liked “Liked story" in page
    assert 'name="feed" value="for-you"' in page, "filters keep the page in For you"
    assert 'name="rated"' not in page, "the feed leaves rated stories out already"


async def test_the_page_says_how_many_ratings_are_needed(web, session, settings):
    source = await make_source(session, "Cold page")
    await _liked_history(session, source, count=5)
    async with mock_client(no_network) as client:
        await foryou.refresh(session, client, settings, now=NOW)
    page = (await web.get("/?feed=for-you&days=0")).text
    assert f"{foryou.MIN_RATINGS - 5} more rated stories" in page


async def test_a_story_rated_since_the_ranking_leaves_the_feed(web, session, settings):
    source = await make_source(session, "Since Feed")
    await _liked_history(session, source)
    story = await _article(session, source, "Rated after ranking", unit(1, 0, 0))
    async with mock_client(no_network) as client:
        await foryou.refresh(session, client, settings, now=NOW)
    session.add(ArticleRating(article_id=story, interest=4, factuality=3, created_at=NOW))
    await session.commit()
    page = (await web.get("/?feed=for-you&days=0")).text
    assert f'id="a{story}"' not in page


async def test_for_you_is_in_the_navigation_and_marked_when_open(web):
    page = (await web.get("/?feed=for-you")).text
    assert '<a href="/?feed=for-you" class="active">For you</a>' in page
    assert '<a href="/" class="">Articles</a>' in page
