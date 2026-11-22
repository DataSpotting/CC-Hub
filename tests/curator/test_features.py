"""Deleting sources, searching articles and the web, and per-platform trends."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from sqlalchemy import func, select

from curator import web as web_module
from curator.articles import ArticleFilters, list_articles, rate_article
from curator.collection import collect_trends, get_state
from curator.collectors import trend_feeds
from curator.collectors.base import CollectorError
from curator.models import (
    Article,
    ArticleScore,
    PublishedPost,
    Source,
    Trend,
)
from curator.seed import seed
from curator.tests.conftest import NOW, make_article, make_source, mock_client
from curator.trends import boards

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


def test_reddit_skips_stickies_and_marks_politics():
    body = {"data": {"children": [
        {"data": {"title": "Pinned", "stickied": True}},
        {"data": {"title": "Vote passes", "permalink": "/r/politics/c/1", "score": 5}},
    ]}}
    (t,) = trend_feeds.parse_reddit(body, "politics")
    assert (t.category, t.detail, t.url) == ("politics", "r/politics", "https://www.reddit.com/r/politics/c/1")
    assert trend_feeds.parse_reddit(body, "news")[0].category == "news"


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
        ("mastodon-tags", "#caturday", "general", 1), ("reddit-news", "Storm hits", "news", 1),
    ]:
        session.add(Trend(source=source, name=name, rank=rank, category=category, detected_at=NOW))
    session.add(Trend(source="bluesky", name="Stale", rank=1, category="news",
                      detected_at=NOW - timedelta(days=3)))
    await session.commit()

    news = await boards(session, lens="news", now=NOW)
    assert {b.key: [t.name for t in b.items] for b in news} == {
        "bluesky": ["Senate vote"], "reddit-news": ["Storm hits"]}
    assert next(b for b in news if b.key == "bluesky").hidden == 1

    everything = await boards(session, now=NOW)
    assert {b.key for b in everything} == {"bluesky", "mastodon-tags", "reddit-news"}
    # News boards come ahead of hashtags.
    assert everything[-1].key == "mastodon-tags"


async def test_story_trends_do_not_feed_the_score_boost(session):
    from curator.scoring import recent_trends

    session.add(Trend(source="google", name="jerome powell", rank=1, detected_at=NOW))
    session.add(Trend(source="reddit-news", name="Some headline words here", rank=1,
                      url="https://r/x", detected_at=NOW))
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


# --- Memes and quote cards, made in the posting app --------------------------


def test_compose_url_hands_the_story_to_the_posting_app(settings):
    from urllib.parse import parse_qs, urlsplit

    from curator.droplet import compose_url

    configured = settings.model_copy(update={"droplet_url": "https://posts.example.com"})
    url = compose_url(configured, "card", words="Fed holds rates", text="Fed holds rates",
                      link="https://reuters.com/a?x=1&y=2", credit="Reuters")
    parts = urlsplit(url)
    assert (parts.netloc, parts.path) == ("posts.example.com", "/compose")
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert query == {"open": "card", "words": "Fed holds rates", "text": "Fed holds rates",
                     "link": "https://reuters.com/a?x=1&y=2", "credit": "Reuters"}
    # Google's link is not one to post; no droplet means no button.
    assert "link=" not in compose_url(configured, "meme", words="x", link="https://news.google.com/rss/articles/A")
    assert compose_url(settings.model_copy(update={"droplet_url": ""}), "meme", words="x") == ""


async def test_articles_offer_the_meme_and_card_makers_when_a_droplet_is_set(web, session, monkeypatch):
    from curator import web as web_module

    source = await make_source(session, "Reuters")
    await make_article(session, source, "Fed holds rates")
    assert "Make a meme" not in (await web.get("/?days=0")).text
    configured = web_module.get_settings().model_copy(update={"droplet_url": "https://posts.example.com"})
    monkeypatch.setattr(web_module, "get_settings", lambda: configured)
    page = (await web.get("/?days=0")).text
    assert "https://posts.example.com/compose?open=meme" in page.replace("&amp;", "&")
    assert "open=card" in page


# --- Reddit without a token --------------------------------------------------

REDDIT_JSON = {"data": {"children": [{"data": {"title": "Vote passes", "permalink": "/r/politics/c/1", "score": 9}}]}}
REDDIT_RSS = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>hot</title>
<entry><title>From the feed</title><link href="https://www.reddit.com/r/politics/comments/1/x/"/></entry></feed>"""


def test_reddit_user_agent_uses_reddits_format(settings):
    from curator.collectors.trend_feeds import reddit_user_agent

    named = settings.model_copy(update={"reddit_user_agent_name": "/u/sam_s"})
    assert reddit_user_agent(named) == "python:news-curator:0.1 (by /u/sam_s)"
    assert "by /u/" not in reddit_user_agent(settings)
    assert "usern" in reddit_user_agent(settings.model_copy(update={"reddit_user_agent_name": "usern"}))


async def test_reddit_falls_back_from_json_to_rss(settings):
    from curator.collectors.trend_feeds import fetch_subreddit as _reddit

    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers["user-agent"]))
        if request.url.host == "old.reddit.com":
            return httpx.Response(403)
        return httpx.Response(200, content=REDDIT_RSS)

    async with mock_client(handler) as client:
        (post,) = await _reddit(client, "politics", settings)
    assert (post.name, post.category, post.detail) == ("From the feed", "politics", "r/politics")
    assert [h for h, _ in seen] == ["old.reddit.com", "www.reddit.com"]
    assert all(agent.startswith("python:news-curator") for _, agent in seen)


async def test_reddit_json_is_used_when_it_works(settings):
    from curator.collectors.trend_feeds import fetch_subreddit as _reddit

    async with mock_client(lambda r: httpx.Response(200, json=REDDIT_JSON)) as client:
        (post,) = await _reddit(client, "politics", settings)
    assert post.volume == 9


async def test_reddit_blocking_is_reported_once_for_all_subreddits(session, settings):
    settings = settings.model_copy(update={"trend_sources": "reddit,bluesky"})

    def handler(request):
        if request.url.host == "public.api.bsky.app":
            return httpx.Response(200, json={"trends": [{"displayName": "Senate vote", "category": "politics"}]})
        return httpx.Response(403)

    async with mock_client(handler) as client:
        count, error = await collect_trends(session, client, settings, now=NOW)
    assert count == 1
    assert error.count("refusing anonymous requests") == 1 and "json HTTP 403, rss HTTP 403" in error
    assert "r/news" not in error
    # Each subreddit is still recorded on its own.
    status = await get_state(session, "trends_status")
    assert status["feeds"]["reddit-news"]["error"] and status["feeds"]["bluesky"]["error"] is None


async def test_reddit_uses_an_app_token_only_when_configured(settings):
    from curator.collectors.trend_feeds import fetch_subreddit as _reddit

    configured = settings.model_copy(update={"reddit_client_id": "id", "reddit_client_secret": "secret"})
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "tok"})
        assert request.headers["authorization"] == "bearer tok"
        return httpx.Response(200, json=REDDIT_JSON)

    async with mock_client(handler) as client:
        await _reddit(client, "politics", configured)
    assert hosts == ["www.reddit.com", "oauth.reddit.com"]


# --- Reddit's pace ------------------------------------------------------------


class _Clock:
    """A clock that moves only when slept on, or by hand."""

    def __init__(self):
        self.now = 100.0
        self.slept: list[float] = []

    async def sleep(self, seconds):
        self.slept.append(round(seconds, 3))
        self.now += seconds

    def __call__(self):
        return self.now


#: Held here: one test swaps the module's name for a factory of these.
_RedditPace = trend_feeds.RedditPace


def _paced(clock, gap=3.0):
    return _RedditPace(gap, sleep=clock.sleep, clock=clock)


async def test_subreddits_wait_their_turn_and_json_is_not_asked_after_a_refusal(settings, monkeypatch):
    from curator.collectors import trend_feeds

    clock = _Clock()
    monkeypatch.setattr(trend_feeds, "RedditPace", lambda gap: _paced(clock, gap))
    seen = []

    def handler(request):
        seen.append(f"{request.url.host}{request.url.path}")
        clock.now += 0.5  # each answer takes a moment
        if request.url.host == "old.reddit.com":
            # How Reddit refuses JSON: off to the login page, which would answer 403.
            return httpx.Response(302, headers={"location": "https://www.reddit.com/login/?dest=x"})
        return httpx.Response(200, content=REDDIT_RSS)

    paced = settings.model_copy(update={"trend_sources": "reddit", "reddit_pace_seconds": 3})
    feeds = trend_feeds.feeds_for(paced, [("austin", "local"), ("news", "news"), ("politics", "politics")])
    async with mock_client(handler) as client:
        for feed in feeds:
            assert await feed.fetch(client)
            clock.now += 1  # storing the board takes a second
    assert seen == [
        "old.reddit.com/r/austin/hot.json", "www.reddit.com/r/austin/hot/.rss",
        "www.reddit.com/r/news/hot/.rss", "www.reddit.com/r/politics/hot/.rss",
    ]
    # Three seconds from the end of one subreddit to the start of the next,
    # less the time that passed anyway.
    assert clock.slept == [2.0, 2.0]


async def test_a_refused_run_still_says_what_reddit_answered(settings):
    from curator.collectors.trend_feeds import fetch_subreddit

    clock = _Clock()
    pace = _paced(clock)

    def handler(request):
        if request.url.host == "old.reddit.com":
            return httpx.Response(302, headers={"location": "/login/?dest=x"})
        return httpx.Response(403)

    async with mock_client(handler) as client:
        for sub in ("news", "politics"):
            with pytest.raises(CollectorError) as refused:
                await fetch_subreddit(client, sub, settings, pace)
            assert "refusing anonymous requests (json HTTP 302 to the login page, rss HTTP 403)" in str(refused.value)


async def test_a_redirect_elsewhere_is_followed(settings):
    from curator.collectors.trend_feeds import fetch_subreddit

    def handler(request):
        if request.url.path == "/r/politics/hot.json":
            return httpx.Response(301, headers={"location": "/r/Politics/hot.json?limit=40"})
        return httpx.Response(200, json=REDDIT_JSON)

    async with mock_client(handler) as client:
        (post,) = await fetch_subreddit(client, "politics", settings, _paced(_Clock()))
    assert post.volume == 9


async def test_a_429_is_waited_out_once_then_the_subreddit_waits_for_the_next_run(settings):
    from curator.collectors.trend_feeds import fetch_subreddit

    clock = _Clock()
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "old.reddit.com":
            return httpx.Response(403)
        return httpx.Response(429, headers={"retry-after": "7"})

    async with mock_client(handler) as client:
        with pytest.raises(CollectorError) as slowed:
            await fetch_subreddit(client, "news", settings, _paced(clock))
    assert "slow down" in str(slowed.value) and "waiting 7s" in str(slowed.value)
    assert clock.slept == [7.0]
    assert seen == ["old.reddit.com", "www.reddit.com", "www.reddit.com"]


async def test_a_429_that_clears_after_the_wait_is_fine_and_long_waits_are_capped(settings):
    from curator.collectors.trend_feeds import RETRY_AFTER_CAP, fetch_subreddit

    clock = _Clock()
    answers = [httpx.Response(429, headers={"retry-after": "600"}), httpx.Response(200, content=REDDIT_RSS)]

    def handler(request):
        if request.url.host == "old.reddit.com":
            return httpx.Response(403)
        return answers.pop(0)

    async with mock_client(handler) as client:
        (post,) = await fetch_subreddit(client, "politics", settings, _paced(clock))
    assert post.name == "From the feed"
    assert clock.slept == [RETRY_AFTER_CAP]


def test_retry_after_reads_seconds_or_a_date():
    from curator.collectors.trend_feeds import RETRY_AFTER_DEFAULT, retry_after

    def answer(value):
        return httpx.Response(429, headers={"retry-after": value} if value is not None else {})

    assert retry_after(answer("12")) == 12
    assert retry_after(answer(None)) == RETRY_AFTER_DEFAULT
    assert retry_after(answer("soon")) == RETRY_AFTER_DEFAULT
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=20), usegmt=True)
    assert 15 <= retry_after(answer(later)) <= 20
