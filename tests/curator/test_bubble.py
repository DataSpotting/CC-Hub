"""Break the bubble: reliable outlets only, no newsletters, widely trending topics first."""

from __future__ import annotations

from datetime import timedelta

from hub.curator import bubble
from hub.curator.models import ArticleRating, PublishedPost, TrendCluster
from hub.curator.timeutils import utcnow
from tests.curator.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    rate_source,
)


async def _cluster(session, label, boards, at=NOW):
    session.add(TrendCluster(detected_at=at, label=label, boards=boards, platforms=len(boards),
                             members=[], score=float(len(boards))))
    await session.commit()


async def _world(session, now=NOW):
    high = await make_rated_source(session, "High Wire", reliability=0.9)
    very = await make_rated_source(session, "Very High Wire", reliability=1.0)
    middling = await make_rated_source(session, "Mostly Wire", reliability=0.7)
    unrated = await make_source(session, "Unrated Blog")
    news = {
        "trending": await make_article(session, high, "Powell signals rate cut ahead", fetched_at=now),
        "quiet_high": await make_article(session, very, "Council approves new library budget", fetched_at=now),
        "quiet_old_high": await make_article(session, high, "Port expands cargo lanes", fetched_at=now - timedelta(days=2)),
        "middling": await make_article(session, middling, "Powell rate cut ahead, says columnist", fetched_at=now),
        "unrated": await make_article(session, unrated, "Powell rate cut ahead, blog says", fetched_at=now),
    }
    await _cluster(session, "Powell rate cut", ["bluesky", "mastodon-links", "googlenews"], now)
    return news


async def run(session, **kw):
    return await bubble.bubble(session, now=NOW, **kw)


async def test_only_high_reliability_web_outlets_appear(session):
    news = await _world(session)
    got = {a.id for a in (await run(session)).articles}
    assert got == {news["trending"].id, news["quiet_high"].id, news["quiet_old_high"].id}


async def test_widely_trending_stories_come_first_then_reliability_and_recency(session):
    news = await _world(session)
    page = await run(session)
    order = [a.id for a in page.articles]
    assert order[0] == news["trending"].id
    # Then the rest by the outlet's reliability (very high before high), newest first.
    assert order[1:] == [news["quiet_high"].id, news["quiet_old_high"].id]
    assert page.trending == {news["trending"].id: page.clusters[0]}
    assert [c.label for c in page.clusters] == ["Powell rate cut"]


async def test_a_topic_on_too_few_boards_is_not_widely_trending(session):
    news = await _world(session)
    session.add(TrendCluster(detected_at=NOW, label="Rodeo parking", boards=["a", "b"], platforms=2,
                             members=[], score=1))
    await make_article(session, await make_rated_source(session, "Local Wire", reliability=0.95),
                       "Rodeo parking fees rise", fetched_at=NOW)
    await session.commit()
    page = await run(session)
    assert "Rodeo parking" not in [c.label for c in page.clusters]
    assert page.articles[0].id == news["trending"].id
    assert len(page.trending) == 1


async def test_the_wider_topic_ranks_above_a_narrower_one(session):
    wire = await make_rated_source(session, "Wide Wire", reliability=0.9)
    narrow = await make_article(session, wire, "Storm surge warning issued", fetched_at=NOW)
    wide = await make_article(session, wire, "Tariff talks resume", fetched_at=NOW - timedelta(days=1))
    await _cluster(session, "Storm surge warning", ["a", "b", "c"])
    await _cluster(session, "Tariff talks resume", ["a", "b", "c", "d", "e"])
    page = await run(session)
    assert [a.id for a in page.articles[:2]] == [wide.id, narrow.id]


async def test_newsletters_never_appear_even_with_a_high_rating(session):
    from hub.curator.models import Source

    wire = await make_rated_source(session, "High Wire", reliability=0.95)
    letter = await make_rated_source(session, "Paid Letter", reliability=0.95)
    letter = await session.get(Source, letter.id)
    letter.source_type = "email"
    await session.commit()
    keep = await make_article(session, wire, "Powell rate cut ahead", fetched_at=NOW)
    await make_article(session, letter, "Powell rate cut ahead: the issue", fetched_at=NOW)
    await _cluster(session, "Powell rate cut", ["a", "b", "c"])
    assert [a.id for a in (await run(session)).articles] == [keep.id]


async def test_rated_posted_duplicate_and_old_stories_are_left_out(session):
    wire = await make_rated_source(session, "High Wire", reliability=0.9)
    shown = await make_article(session, wire, "Story one", fetched_at=NOW)
    rated = await make_article(session, wire, "Story two", fetched_at=NOW)
    posted = await make_article(session, wire, "Story three", fetched_at=NOW)
    await make_article(session, wire, "Story four", fetched_at=NOW, duplicate_of_id=shown.id)
    await make_article(session, wire, "Story five", fetched_at=NOW - timedelta(days=8))
    session.add_all([
        ArticleRating(article_id=rated.id, interest=5, factuality=5, created_at=NOW),
        PublishedPost(article_id=posted.id, idempotency_key="k", status="sent"),
    ])
    await session.commit()
    assert [a.id for a in (await run(session)).articles] == [shown.id]


async def test_the_high_band_starts_above_point_eight(session):
    wire = await make_source(session, "Edge Wire")
    await rate_source(session, wire, reliability=0.8)
    await make_article(session, wire, "Right on the edge", fetched_at=NOW)
    assert (await run(session)).articles == []


async def test_pages_split_the_list(session):
    wire = await make_rated_source(session, "High Wire", reliability=0.9)
    for n in range(5):
        await make_article(session, wire, f"Story {n}", fetched_at=NOW - timedelta(minutes=n))
    first = await run(session, page=1, page_size=2)
    last = await run(session, page=3, page_size=2)
    assert first.total == 5 and len(first.articles) == 2 and len(last.articles) == 1


async def test_with_no_trend_data_it_is_still_the_reliable_list(session):
    wire = await make_rated_source(session, "High Wire", reliability=0.9)
    await make_article(session, wire, "A story", fetched_at=NOW)
    page = await run(session)
    assert len(page.articles) == 1 and page.clusters == [] and page.trending == {}


# --- the page --------------------------------------------------------------------------


async def test_the_page_shows_the_view_with_its_explanation(web, session):
    news = await _world(session, utcnow())
    page = (await web.get("/?feed=bubble")).text
    assert "Break the bubble" in page and "outlets rated" in page
    assert news["trending"].title in page and news["unrated"].title not in page
    assert "trending on 3 boards: Powell rate cut" in page
    assert 'name="agency"' not in page  # the filter form does not apply here


async def test_the_page_says_so_when_nothing_is_trending(web, session):
    wire = await make_rated_source(session, "High Wire", reliability=0.9)
    await make_article(session, wire, "A story", fetched_at=utcnow())
    page = (await web.get("/?feed=bubble")).text
    assert "No topic is trending on 3+ boards right now" in page


async def test_the_nav_has_the_link_and_marks_it_active(web):
    page = (await web.get("/?feed=bubble")).text
    assert 'href="/?feed=bubble" class="active"' in page
    assert 'href="/" class="active"' not in page
