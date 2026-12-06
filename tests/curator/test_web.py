from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from hub.curator.articles import (
    ArticleFilters,
    RatingRejected,
    list_articles,
    rate_article,
)
from hub.curator.housekeeping import prune
from hub.curator.models import (
    Article,
    ArticleRating,
    ArticleScore,
    PublishedPost,
    Source,
    Topic,
    Trend,
)
from hub.curator.timeutils import format_local, utcnow
from tests.curator.conftest import NOW, make_article, make_source

LOCAL = {"origin": "http://127.0.0.1:8001"}


async def _score(session, article, combined, relevance=3):
    session.add(ArticleScore(article_id=article.id, relevance=relevance,
                             combined_score=combined,
                             model_version="llama3.2", scored_at=NOW))
    await session.commit()


# --- Ratings -----------------------------------------------------------------


async def test_rating_is_stored_with_the_scoring_model(session):
    source = await make_source(session)
    article = await make_article(session, source)
    await _score(session, article, 50)
    rating = await rate_article(session, article.id, "4", "5", "  Useful.  ", now=NOW)
    assert (rating.interest, rating.factuality, rating.feedback_text) == (4, 5, "Useful.")
    assert rating.model_version == "llama3.2"


@pytest.mark.parametrize(("interest", "factuality"), [("0", "3"), ("3", "6"), ("x", "3"),
                                                      (None, "3")])
async def test_out_of_range_rating_is_refused(session, interest, factuality):
    source = await make_source(session)
    article = await make_article(session, source)
    with pytest.raises(RatingRejected):
        await rate_article(session, article.id, interest, factuality, None)
    assert await session.scalar(select(func.count(ArticleRating.id))) == 0


async def test_rating_again_keeps_history(session):
    source = await make_source(session)
    article = await make_article(session, source)
    await rate_article(session, article.id, 2, 2, "meh", now=NOW)
    await rate_article(session, article.id, 5, 4, "actually great", now=NOW + timedelta(1))
    await session.refresh(article, ["ratings"])
    assert len(article.ratings) == 2
    assert article.latest_rating.feedback_text == "actually great"


# --- Listing -----------------------------------------------------------------


async def test_list_orders_by_score_with_unscored_last(session):
    source = await make_source(session)
    low = await make_article(session, source, "Low")
    high = await make_article(session, source, "High")
    await make_article(session, source, "Unscored")
    await _score(session, low, 20)
    await _score(session, high, 90)

    rows, total = await list_articles(session, ArticleFilters(), now=NOW)
    assert [a.title for a in rows] == ["High", "Low", "Unscored"]
    assert total == 3

    rows, total = await list_articles(session, ArticleFilters(min_score=50), now=NOW)
    assert [a.title for a in rows] == ["High"]


async def test_list_filters(session):
    source = await make_source(session)
    topic = Topic(name="Texas News", category="Local")
    session.add(topic)
    await session.commit()
    rated = await make_article(session, source, "Rated")
    rated.topic_id = topic.id
    old = await make_article(session, source, "Old", fetched_at=NOW - timedelta(days=10))
    await make_article(session, source, "Copy", duplicate_of_id=old.id)
    await session.commit()
    await rate_article(session, rated.id, 4, 4, None, now=NOW)

    titles = lambda rows: sorted(a.title for a in rows[0])  # noqa: E731
    assert titles(await list_articles(session, ArticleFilters(rated="yes"), now=NOW)) == ["Rated"]
    assert titles(await list_articles(session, ArticleFilters(topic_id=topic.id), now=NOW)) == [
        "Rated"]
    assert titles(await list_articles(session, ArticleFilters(days=7), now=NOW)) == ["Rated"]
    assert titles(await list_articles(session, ArticleFilters(days=None), now=NOW)) == [
        "Old", "Rated"]
    assert "Copy" in titles(
        await list_articles(session, ArticleFilters(days=None, show_duplicates=True), now=NOW)
    )


# --- Housekeeping ------------------------------------------------------------


async def test_prune_keeps_rated_and_posted_articles(session):
    source = await make_source(session)
    old = NOW - timedelta(days=90)
    doomed = await make_article(session, source, "Old unrated", fetched_at=old)
    await _score(session, doomed, 10)
    rated = await make_article(session, source, "Old rated", fetched_at=old)
    posted = await make_article(session, source, "Old posted", fetched_at=old)
    await make_article(session, source, "Recent", fetched_at=NOW)
    await rate_article(session, rated.id, 5, 5, "keep me", now=old)
    session.add(PublishedPost(article_id=posted.id, idempotency_key="k1", status="posted"))
    session.add(Trend(source="google", name="old", rank=1, detected_at=old))
    await session.commit()

    dry = await prune(session, 60, now=NOW, dry_run=True)
    assert dry.articles == 1
    assert await session.scalar(select(func.count(Article.id))) == 4

    result = await prune(session, 60, now=NOW)
    assert (result.articles, result.trends) == (1, 1)
    session.expire_all()
    titles = sorted((await session.scalars(select(Article.title))).all())
    assert titles == ["Old posted", "Old rated", "Recent"]
    # The score went with its article.
    assert await session.scalar(select(func.count(ArticleScore.id))) == 0


async def test_pruning_an_original_keeps_its_rated_duplicate(session):
    source = await make_source(session)
    old = NOW - timedelta(days=90)
    original = await make_article(session, source, "Original", fetched_at=old)
    copy = await make_article(session, source, "Copy", fetched_at=old,
                              duplicate_of_id=original.id)
    copy_id = copy.id  # read before expire_all
    await rate_article(session, copy_id, 3, 3, None, now=old)
    await prune(session, 60, now=NOW)
    session.expire_all()
    kept = await session.get(Article, copy_id)
    assert kept is not None
    assert kept.duplicate_of_id is None


# --- Pages -------------------------------------------------------------------


async def test_pages_render(web, session):
    source = await make_source(session)
    await make_article(session, source, "Fed holds rates")
    session.add(Topic(name="Geopolitics", category="Foreign Affairs"))
    session.add(Trend(source="bluesky", name="jerome powell", rank=1, volume=200000,
                      category="politics", detected_at=utcnow()))
    await session.commit()

    # Any time: the article is dated at the fixed NOW, which drifts out of the
    # default 7-day window as the real date moves on.
    page = await web.get("/?days=0")
    assert page.status_code == 200
    assert "Fed holds rates" in page.text
    assert "jerome powell" in page.text

    page = await web.get("/sources")
    assert page.status_code == 200
    assert "Geopolitics" in page.text
    assert "Test Feed" in page.text


async def test_hostile_title_renders_escaped(web, session):
    source = await make_source(session)
    await make_article(session, source, '<script>alert("x")</script>',
                       summary="<img src=x onerror=alert(1)>")
    page = await web.get("/?days=0")
    assert "<script>alert" not in page.text
    assert "&lt;script&gt;" in page.text
    assert "<img src=x" not in page.text


async def test_rate_form_saves_and_redirects_back(web, session):
    source = await make_source(session)
    article = await make_article(session, source)
    response = await web.post(
        f"/articles/{article.id}/rate",
        data={"interest": "5", "factuality": "4", "feedback": "Good & useful #1",
              "next": "/?rated=no"},
        headers=LOCAL,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?rated=no&msg=")
    assert location.endswith(f"#a{article.id}")
    await session.rollback()
    rating = await session.scalar(select(ArticleRating))
    assert rating.feedback_text == "Good & useful #1"


async def test_rate_form_rejects_bad_values(web, session):
    source = await make_source(session)
    article = await make_article(session, source)
    response = await web.post(f"/articles/{article.id}/rate",
                              data={"interest": "9", "factuality": "4"}, headers=LOCAL)
    assert "error=" in response.headers["location"]
    assert await session.scalar(select(func.count(ArticleRating.id))) == 0


@pytest.mark.parametrize("next_url", ["https://evil.example/", "//evil.example/", "/\\evil"])
async def test_rate_never_redirects_off_site(web, session, next_url):
    source = await make_source(session)
    article = await make_article(session, source)
    response = await web.post(f"/articles/{article.id}/rate",
                              data={"interest": "3", "factuality": "3", "next": next_url},
                              headers=LOCAL)
    assert response.headers["location"].startswith("/?msg=")


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://evil.example"},
        {"origin": "null"},
        {"origin": "http://127.0.0.1:3000"},  # another local site is another site
        {"referer": "https://evil.example/page"},
    ],
)
async def test_cross_site_posts_are_refused(web, session, headers):
    source = await make_source(session)
    article = await make_article(session, source)
    response = await web.post(f"/articles/{article.id}/rate",
                              data={"interest": "3", "factuality": "3"}, headers=headers)
    assert response.status_code == 403
    assert await session.scalar(select(func.count(ArticleRating.id))) == 0


async def test_non_local_host_is_refused(web):
    # What a DNS-rebinding page would send.
    response = await web.get("/", headers={"host": "attacker.example:8001"})
    assert response.status_code == 403


async def test_add_source_validates(web, session):
    bad = await web.post("/sources/add", headers=LOCAL, data={
        "name": "Evil", "source_type": "rss", "target": "javascript:alert(1)"})
    assert "error=" in bad.headers["location"]
    good = await web.post("/sources/add", headers=LOCAL, data={
        "name": "KUT", "source_type": "rss", "target": "https://www.kut.org/rss.xml",
        "credibility": "0.8"})
    assert "msg=" in good.headers["location"]
    await session.rollback()
    source = await session.scalar(select(Source).where(Source.name == "KUT"))
    assert source.config == {"url": "https://www.kut.org/rss.xml"}


async def test_source_with_articles_cannot_be_deleted(web, session):
    source = await make_source(session)
    await make_article(session, source)
    response = await web.post(f"/sources/{source.id}/delete", headers=LOCAL)
    assert "tick+the+box" in response.headers["location"]
    await session.rollback()
    assert await session.get(Source, source.id) is not None


async def test_topic_add_update_delete(web, session):
    await web.post("/topics/add", headers=LOCAL, data={
        "name": "Energy", "category": "Economy", "keywords": "oil, gas , ,opec"})
    await session.rollback()
    topic = await session.scalar(select(Topic).where(Topic.name == "Energy"))
    assert topic.keywords == ["oil", "gas", "opec"]
    await web.post(f"/topics/{topic.id}/update", headers=LOCAL,
                   data={"category": "Markets", "keywords": "oil"})
    await session.refresh(topic)
    assert (topic.category, topic.is_active) == ("Markets", False)
    topic_id = topic.id  # read before the rollback expires it
    await web.post(f"/topics/{topic_id}/delete", headers=LOCAL)
    await session.rollback()
    assert await session.get(Topic, topic_id) is None


def test_format_local_avoids_platform_specific_strftime():
    # %-I is glibc-only; this runs on Windows. 15:00 UTC is 10:00 in Chicago (CDT).
    assert format_local(NOW) == "Sep 29, 10:00 AM"
    assert format_local(None) == "—"


# --- CLI ---------------------------------------------------------------------


async def test_seed_is_idempotent(session, settings):
    from hub.curator.seed import seed

    first = await seed(session, settings)
    second = await seed(session, settings)
    assert first["topics"] == 12 and first["sources"] >= 20
    assert second == {"topics": 0, "sources": 0, "descriptions": 0}
    searches = (await session.scalars(select(Source).where(Source.source_type == "search"))).all()
    assert searches and all(s.is_active for s in searches)
    texas = [s.name for s in (await session.scalars(select(Source))).all() if s.name.startswith("Texas: ")]
    assert "Texas: Comptroller" in texas and "Texas: Texas Standard" in texas
    assert not (await session.scalars(select(Source).where(Source.source_type == "newsapi"))).all(), \
        "NewsAPI is only a backup now: no searches of its own"


async def test_seed_turns_off_the_old_newsapi_searches(session, settings):
    from hub.curator.seed import seed

    old = await make_source(session, "NewsAPI: Business", source_type="newsapi",
                            config={"query": "earnings"})
    mine = await make_source(session, "My NewsAPI search", source_type="newsapi",
                             config={"query": "pickleball"})
    old_id, mine_id = old.id, mine.id
    added = await seed(session, settings)
    assert added["retired"] == 1
    assert (await session.get(Source, old_id)).is_active is False
    assert (await session.get(Source, mine_id)).is_active is True, "one the operator made stays on"


async def test_seed_upgrades_untouched_descriptions_only(session, settings):
    from hub.curator.models import Topic
    from hub.curator.seed import PREVIOUS_DESCRIPTIONS, TOPICS, seed

    session.add_all([
        Topic(name="Geopolitics", description=PREVIOUS_DESCRIPTIONS["Geopolitics"][0]),
        Topic(name="Texas News", description="My own words about Texas."),
    ])
    await session.commit()

    added = await seed(session, settings)

    by_name = {t.name: t for t in (await session.scalars(select(Topic))).all()}
    current = {spec["name"]: spec["description"] for spec in TOPICS}
    assert by_name["Geopolitics"].description == current["Geopolitics"]
    assert by_name["Texas News"].description == "My own words about Texas."
    assert added["descriptions"] == 1
    assert "speedrun" in by_name["Gaming"].keywords


async def test_the_header_links_to_the_posting_and_metrics_apps_only_when_set(web, monkeypatch):
    from hub.curator.config import get_settings

    page = (await web.get("/sources")).text
    assert "Metrics ↗" not in page
    monkeypatch.setattr(get_settings(), "metrics_url", "http://192.168.1.208:8002")
    monkeypatch.setattr(get_settings(), "droplet_public_url", "https://post.cypherreport.com")
    page = (await web.get("/sources")).text
    assert 'href="http://192.168.1.208:8002/"' in page and 'href="https://post.cypherreport.com/"' in page
