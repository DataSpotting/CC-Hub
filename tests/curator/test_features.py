"""Deleting sources, searching articles and the web, and per-platform trends."""

from __future__ import annotations

from datetime import timedelta

import httpx
from sqlalchemy import func, select

from hub.curator import web as web_module
from hub.curator.articles import ArticleFilters, list_articles, rate_article
from hub.curator.collection import collect_trends, get_state
from hub.curator.collectors import trend_feeds
from hub.curator.models import (
    Article,
    ArticleScore,
    PublishedPost,
    Source,
    Trend,
)
from hub.curator.seed import seed
from hub.curator.trends import boards
from tests.curator.conftest import NOW, make_article, make_source, mock_client

LOCAL = {"origin": "http://127.0.0.1:8001"}


# --- Deleting a source -------------------------------------------------------


async def test_delete_with_articles_takes_scores_ratings_and_keeps_posts(web, session):
    gone = await make_source(session, "Gone Feed")
    other = await make_source(session, "Other Feed")
    original = await make_article(session, gone, "Original story")
    copy = await make_article(session, other, "Copy elsewhere", duplicate_of_id=original.id)
    session.add(ArticleScore(article_id=original.id, relevance=4, combined_score=70,
                             model_version="m", scored_at=NOW))
    post = PublishedPost(article_id=original.id, idempotency_key="k1", status="posted")
    session.add(post)
    await session.commit()
    await rate_article(session, original.id, 4, 4, "good", now=NOW)
    ids = (gone.id, copy.id, post.id)

    response = await web.post(f"/sources/{ids[0]}/delete", headers=LOCAL, data={"confirm": "on"})
    assert response.status_code == 303 and "Deleted+Gone+Feed" in response.headers["location"]

    await session.rollback()
    session.expire_all()
    assert await session.scalar(select(Source.id).where(Source.id == ids[0])) is None
    assert await session.scalar(select(func.count(Article.id)).where(Article.source_id == ids[0])) == 0
    assert await session.scalar(select(func.count(ArticleScore.id))) == 0
    kept = await session.get(Article, ids[1])
    assert kept is not None and kept.duplicate_of_id is None
    assert (await session.get(PublishedPost, ids[2])).article_id is None


async def test_deleted_seed_source_is_not_put_back(web, session, settings):
    await seed(session, settings)
    source = await session.scalar(select(Source).where(Source.source_type == "rss"))
    name = source.name
    await web.post(f"/sources/{source.id}/delete", headers=LOCAL)
    await session.rollback()
    await seed(session, settings)
    assert await session.scalar(select(Source.id).where(Source.name == name)) is None


# --- Searching stored articles -----------------------------------------------


async def _search(session, **kw):
    rows, _total = await list_articles(session, ArticleFilters(days=0, **kw), now=NOW)
    return sorted(a.title for a in rows)



async def test_an_article_with_no_published_time_sorts_after_the_dated_ones(session):
    # SQLite put NULLs last in a descending sort and the list was built on it;
    # PostgreSQL puts them first unless told otherwise.
    source = await make_source(session)
    undated = await make_article(session, source, "No date")
    dated = await make_article(session, source, "Dated")
    dated.published_at = NOW
    await session.commit()
    rows, _total = await list_articles(session, ArticleFilters(days=0), now=NOW)
    assert [a.title for a in rows] == ["Dated", "No date"]
    assert undated.published_at is None

async def test_keywords_all_must_match_in_any_order_with_phrases_and_exclusions(session):
    reuters = await make_source(session, "Reuters World")
    local = await make_source(session, "KUT")
    await make_article(session, reuters, "Fed cuts interest rate", summary=None)
    await make_article(session, reuters, "Rate talks stall", summary="The Fed disagrees")
    await make_article(session, local, "Austin budget", summary="100% of the rate")
    assert await _search(session, q="rate fed") == ["Fed cuts interest rate", "Rate talks stall"]
    assert await _search(session, q='"interest rate"') == ["Fed cuts interest rate"]
    # An exclusion keeps articles that have no summary at all.
    assert await _search(session, q="rate -disagrees") == ["Austin budget", "Fed cuts interest rate"]
    assert await _search(session, q="reuters") == ["Fed cuts interest rate", "Rate talks stall"]
    # % is a character, not a wildcard.
    assert await _search(session, q="100%") == ["Austin budget"]
    assert await _search(session, q="%") == ["Austin budget"]


async def test_agency_filter_prefers_an_exact_outlet_over_a_partial_one(session):
    ap = await make_source(session, "AP")
    other = await make_source(session, "Appalachian News")
    credited = await make_source(session, "AP News feed")
    credited.attribution = "AP"
    await session.commit()
    await make_article(session, ap, "One")
    await make_article(session, other, "Two")
    await make_article(session, credited, "Three")
    assert await _search(session, agency="ap") == ["One", "Three"]
    assert await _search(session, agency="appal") == ["Two"]
    assert await _search(session, agency="nobody") == []


async def test_index_page_filters_by_search_and_agency(web, session):
    a = await make_source(session, "Reuters")
    b = await make_source(session, "BBC")
    await make_article(session, a, "Tariffs rise")
    await make_article(session, b, "Tariffs fall")
    page = await web.get("/?q=tariffs&agency=Reuters")
    assert "Tariffs rise" in page.text and "Tariffs fall" not in page.text
    assert 'value="BBC"' in page.text  # offered as an agency to pick


# --- Searching the web -------------------------------------------------------

GOOGLE = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>s</title>
<item><title>Tariffs rise - Reuters</title><link>https://news.google.com/rss/articles/A1</link>
<pubDate>Mon, 05 Oct 2026 14:00:00 GMT</pubDate><source url="https://reuters.com">Reuters</source></item>
<item><title>Tariffs fall - BBC</title><link>https://news.google.com/rss/articles/B2</link>
<pubDate>Mon, 05 Oct 2026 13:00:00 GMT</pubDate><source url="https://bbc.com">BBC</source></item>
</channel></rss>"""


def _fake_web(monkeypatch, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(200, content=GOOGLE)

    monkeypatch.setattr(web_module, "make_web_client", lambda: mock_client(handler))


async def test_web_search_lists_results_and_keeps_the_ticked_ones(web, session, monkeypatch):
    seen: list[str] = []
    _fake_web(monkeypatch, seen)
    page = await web.get("/search?q=tariffs&days=7")
    assert "Tariffs rise" in page.text and "Tariffs fall" in page.text
    assert "when%3A7d" in seen[0]

    response = await web.post("/search/save", headers=LOCAL, data={
        "q": "tariffs", "days": "7", "pick": "0",
        "title": ["Tariffs rise", "Tariffs fall"],
        "url": ["https://reuters.com/a", "https://bbc.com/b"],
        "publisher": ["Reuters", "BBC"],
        "published": ["2026-10-05T14:00:00+00:00", ""],
    })
    assert response.status_code == 303 and "Kept+1+new" in response.headers["location"]
    await session.rollback()
    article = await session.scalar(select(Article).where(Article.title == "Tariffs rise"))
    assert article is not None and article.source.name == "Reuters"
    assert await session.scalar(select(func.count(Article.id))) == 1

    # Searching again marks what is already kept.
    def handler(request):
        return httpx.Response(200, content=GOOGLE.replace(b"news.google.com/rss/articles/A1", b"reuters.com/a"))
    monkeypatch.setattr(web_module, "make_web_client", lambda: mock_client(handler))
    page = await web.get("/search?q=tariffs")
    assert page.text.count("already stored") == 1


async def test_a_search_result_that_is_not_a_web_address_is_never_shown(web, monkeypatch):
    def handler(request):
        return httpx.Response(200, content=GOOGLE.replace(
            b"https://news.google.com/rss/articles/A1", b"javascript:alert(document.domain)"))
    monkeypatch.setattr(web_module, "make_web_client", lambda: mock_client(handler))
    page = await web.get("/search?q=tariffs")
    assert "javascript:" not in page.text and "Tariffs rise" not in page.text
    assert "Tariffs fall" in page.text


async def test_web_search_failure_is_shown_not_raised(web, monkeypatch):
    monkeypatch.setattr(web_module, "make_web_client",
                        lambda: mock_client(lambda r: httpx.Response(503)))
    page = await web.get("/search?q=tariffs")
    assert page.status_code == 200 and "503" in page.text


async def test_saving_nothing_or_garbage_is_refused(web):
    nothing = await web.post("/search/save", headers=LOCAL, data={
        "q": "x", "title": ["a"], "url": ["https://a.com/x"], "publisher": [""], "published": [""]})
    assert "Tick+the+articles" in nothing.headers["location"]
    ragged = await web.post("/search/save", headers=LOCAL, data={
        "q": "x", "pick": "0", "title": ["a", "b"], "url": ["https://a.com/x"]})
    assert "could+not+be+read" in ragged.headers["location"]


# --- Trends, platform by platform -------------------------------------------


def test_bluesky_trends_carry_their_category():
    body = {"trends": [
        {"displayName": "Senate vote", "category": "politics", "postCount": 9000, "link": "/search?q=x"},
        {"displayName": "Cat video", "category": "pop-culture", "postCount": 80},
        {"displayName": ""},
    ]}
    a, b = trend_feeds.parse_bluesky(body)
    assert (a.category, a.volume, a.url) == ("politics", 9000, "https://bsky.app/search?q=x")
    assert b.category == "general" and b.url is None
    old = trend_feeds.parse_bluesky({"topics": [{"topic": "Tariffs", "link": "javascript:alert(1)"}]})
    assert old[0].name == "Tariffs" and old[0].url is None


def test_mastodon_links_are_news_and_tags_are_not():
    links = trend_feeds.parse_mastodon_links([
        {"url": "https://nyt.com/a", "title": " Big  story ", "provider_name": "NYT",
         "history": [{"accounts": "40"}, {"accounts": "10"}]},
        {"url": "ftp://bad", "title": "x"},
    ])
    assert [(t.name, t.category, t.volume, t.detail) for t in links] == [("Big story", "news", 50, "NYT")]
    (tag,) = trend_feeds.parse_mastodon_tags([{"name": "caturday", "url": "https://m/tags/caturday"}])
    assert tag.name == "#caturday" and tag.category == "general"


async def test_each_platform_is_stored_apart_and_one_failing_does_not_stop_the_rest(session, settings):
    settings = settings.model_copy(update={
        "trend_sources": "bluesky,mastodon", "mastodon_instance": "mastodon.example"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.api.bsky.app":
            return httpx.Response(200, json={"trends": [
                {"displayName": "Senate vote", "category": "politics"}]})
        if request.url.path.endswith("/trends/links"):
            return httpx.Response(200, json=[{"url": "https://x.com/a", "title": "Story"}])
        return httpx.Response(500)

    async with mock_client(handler) as client:
        count, error = await collect_trends(session, client, settings, now=NOW)
    assert count == 2 and "hashtags" in error and "Bluesky" not in error
    status = await get_state(session, "trends_status")
    assert status["feeds"]["bluesky"] == {"count": 1, "error": None}
    assert status["feeds"]["mastodon-tags"]["error"]

    keys = {t.source for t in (await session.scalars(select(Trend))).all()}
    assert keys == {"bluesky", "mastodon-links"}


async def test_boards_keep_platforms_apart_and_the_news_lens_filters(session):
    for source, name, category, rank in [
        ("bluesky", "Senate vote", "politics", 1), ("bluesky", "Cat video", "general", 2),
        ("mastodon-tags", "#caturday", "general", 1), ("googlenews-nation", "Storm hits", "news", 1),
    ]:
        session.add(Trend(source=source, name=name, rank=rank, category=category, detected_at=NOW))
    session.add(Trend(source="bluesky", name="Stale", rank=1, category="news",
                      detected_at=NOW - timedelta(days=3)))
    await session.commit()

    news = await boards(session, lens="news", now=NOW)
    assert {b.key: [t.name for t in b.items] for b in news} == {
        "bluesky": ["Senate vote"], "googlenews-nation": ["Storm hits"]}
    assert next(b for b in news if b.key == "bluesky").hidden == 1

    everything = await boards(session, now=NOW)
    assert {b.key for b in everything} == {"bluesky", "mastodon-tags", "googlenews-nation"}
    # News boards come ahead of hashtags.
    assert everything[-1].key == "mastodon-tags"


async def test_story_trends_do_not_feed_the_score_boost(session):
    from hub.curator.scoring import recent_trends

    session.add(Trend(source="google", name="jerome powell", rank=1, detected_at=NOW))
    session.add(Trend(source="googlenews-nation", name="Some headline words here", rank=1,
                      url="https://news.example/x", detected_at=NOW))
    await session.commit()
    assert [t.name for t in await recent_trends(session, NOW)] == ["jerome powell"]


async def test_trends_page_and_lens(web, session):
    session.add(Trend(source="bluesky", name="Senate vote", rank=1, category="politics",
                      detected_at=web_module.utcnow()))
    session.add(Trend(source="mastodon-tags", name="#caturday", rank=1, category="general",
                      detected_at=web_module.utcnow()))
    await session.commit()
    news = await web.get("/trends")
    assert "Senate vote" in news.text and "#caturday" not in news.text
    everything = await web.get("/trends?lens=all")
    assert "#caturday" in everything.text


# --- Local news: Google News's local sections ----------------------------------

LOCAL_FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Austin</title>
<item><title>Council votes on budget - KUT</title><link>https://news.google.com/rss/articles/abc</link>
<source url="https://www.kut.org">KUT</source></item></channel></rss>"""


def test_local_places_are_read_as_written_once_each(settings):
    many = settings.model_copy(update={"google_news_local": " Austin , san  antonio, austin,, -- "})
    assert many.local_places == ["Austin", "san antonio"]
    assert settings.model_copy(update={"google_news_local": ""}).local_places == []


async def test_a_local_place_is_its_own_board_on_the_local_tab(session, settings):
    settings = settings.model_copy(update={"trend_sources": "googlenews", "google_news_local": "San Antonio"})
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.raw_path.decode())
        return httpx.Response(200, content=LOCAL_FEED)

    async with mock_client(handler) as client:
        count, error = await collect_trends(session, client, settings, now=NOW)
    assert (count, error) == (3, None)  # the U.S. and World front pages, then the place
    assert any(path.startswith("/rss/headlines/section/geo/San%20Antonio?") for path in asked)

    (local,) = await boards(session, lens="local", now=NOW)
    assert local.key == "googlenews-local-san-antonio"
    assert local.label == "Google News · San Antonio local news"
    assert [(t.name, t.category, t.detail) for t in local.items] == [("Council votes on budget", "local", "KUT")]
    # Local stays out of the national news view.
    assert "googlenews-local-san-antonio" not in {b.key for b in await boards(session, lens="news", now=NOW)}


async def test_a_platform_name_the_app_no_longer_knows_is_passed_over(session, settings):
    settings = settings.model_copy(update={"trend_sources": "retired,bluesky"})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"trends": [{"displayName": "Senate vote", "category": "politics"}]})

    async with mock_client(handler) as client:
        count, error = await collect_trends(session, client, settings, now=NOW)
    assert (count, error) == (1, None)


# --- Memes and quote cards, made in the posting app --------------------------


def test_compose_url_hands_the_story_to_the_posting_app(settings):
    from urllib.parse import parse_qs, urlsplit

    from hub.curator.handoff import compose_url

    configured = settings.model_copy(update={"droplet_public_url": "https://posts.example.com"})
    url = compose_url(configured, "card", words="Fed holds rates", text="Fed holds rates",
                      link="https://reuters.com/a?x=1&y=2", credit="Reuters")
    parts = urlsplit(url)
    assert (parts.netloc, parts.path) == ("posts.example.com", "/compose")
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert query == {"open": "card", "words": "Fed holds rates", "text": "Fed holds rates",
                     "link": "https://reuters.com/a?x=1&y=2", "credit": "Reuters"}
    # Google's link is not one to post; no droplet means no button.
    assert "link=" not in compose_url(configured, "meme", words="x", link="https://news.google.com/rss/articles/A")
    assert compose_url(settings.model_copy(update={"droplet_public_url": ""}), "meme", words="x") == ""


async def test_articles_offer_the_meme_and_card_makers_when_a_droplet_is_set(web, session, monkeypatch):
    from hub.curator import web as web_module

    source = await make_source(session, "Reuters")
    await make_article(session, source, "Fed holds rates")
    assert "Make a meme" not in (await web.get("/?days=0")).text
    configured = web_module.get_settings().model_copy(update={"droplet_public_url": "https://posts.example.com"})
    monkeypatch.setattr(web_module, "get_settings", lambda: configured)
    page = (await web.get("/?days=0")).text
    assert "https://posts.example.com/compose?open=meme" in page.replace("&amp;", "&")
    assert "open=card" in page
