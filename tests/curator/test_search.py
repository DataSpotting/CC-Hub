"""Searching Google News, with GDELT and NewsAPI behind it, and real links."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import select

from hub.curator import links
from hub.curator.collection import collect_articles
from hub.curator.collectors import gdelt, google_news
from hub.curator.models import Article, Source
from tests.curator.conftest import NOW, make_source, mock_client

GOOGLE_FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Search</title>
<item><title>Fed holds rates steady - Reuters</title>
<link>https://news.google.com/rss/articles/CBMiAAA?oc=5</link>
<pubDate>Mon, 05 Oct 2026 14:00:00 GMT</pubDate>
<description>&lt;a href="x"&gt;Fed holds rates steady&lt;/a&gt;</description>
<source url="https://www.reuters.com">Reuters</source></item>
<item><title>Markets cheer the pause - The New York Times</title>
<link>https://news.google.com/rss/articles/CBMiBBB?oc=5</link>
<pubDate>Mon, 05 Oct 2026 13:00:00 GMT</pubDate>
<source url="https://www.nytimes.com">The New York Times</source></item>
</channel></rss>"""

GDELT_ANSWER = {"articles": [
    {"url": "https://www.example.com/fed", "title": "The Fed pauses", "seendate": "20261005T120000Z",
     "domain": "example.com", "language": "English"},
]}


def test_google_titles_lose_the_outlet_and_credit_it_instead():
    import feedparser

    items = google_news.parse_entries(feedparser.parse(GOOGLE_FEED).entries)
    assert [(a.title, a.publisher) for a in items] == [
        ("Fed holds rates steady", "Reuters"), ("Markets cheer the pause", "The New York Times")]
    assert items[0].summary is None and items[0].published_at is not None
    query = parse_qs(urlsplit(google_news.search_url('"Federal Reserve" OR FOMC')).query)
    assert query["q"] == ['"Federal Reserve" OR FOMC when:1d'] and query["ceid"] == ["US:en"]


def test_gdelt_needs_its_or_runs_in_parentheses():
    assert gdelt.gdelt_query('"Federal Reserve" OR FOMC OR "interest rates"') == \
        '("Federal Reserve" OR FOMC OR "interest rates")'
    assert gdelt.gdelt_query("Texas (legislature OR governor)") == "Texas (legislature OR governor)"
    assert gdelt.gdelt_query("climate -sports") == "climate -sports"
    (item,) = gdelt.parse_articles(GDELT_ANSWER["articles"])
    assert item.publisher == "example.com" and item.published_at.hour == 12


def _sites(*, google=True, gdelt_ok=True, newsapi=True, seen=None):
    seen = seen if seen is not None else []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        seen.append(host)
        if host == "news.google.com":
            return httpx.Response(200, content=GOOGLE_FEED) if google else httpx.Response(503)
        if host == "api.gdeltproject.org":
            return httpx.Response(200, json=GDELT_ANSWER) if gdelt_ok else httpx.Response(200, text="Your search was too short.")
        if host == "newsapi.org":
            if not newsapi:
                return httpx.Response(500, json={"status": "error"})
            return httpx.Response(200, json={"status": "ok", "articles": [
                {"title": "From NewsAPI", "url": "https://n.example/1", "source": {"name": "N"}}]})
        return httpx.Response(404)

    return handler, seen


async def test_a_search_uses_google_and_credits_each_outlet(session, settings):
    await make_source(session, "NYT World", source_type="rss", config={"url": "https://x"},
                      credibility=0.9, is_active=False)
    nyt = (await session.scalars(select(Source).where(Source.name == "NYT World"))).one()
    nyt.attribution = "The New York Times"
    await make_source(session, "Search: Fed", source_type="search", config={"query": "Fed"})
    handler, seen = _sites()
    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert not report.failed and "api.gdeltproject.org" not in seen
    articles = (await session.scalars(select(Article).order_by(Article.title))).all()
    assert {a.source.name for a in articles} == {"Reuters", "The New York Times"}
    credited = {a.source.name: a.source.credibility for a in articles}
    assert credited["The New York Times"] == 0.9, "an outlet a feed already covers keeps its credibility"
    search = (await session.scalars(select(Source).where(Source.name == "Search: Fed"))).one()
    assert search.last_error is None


async def test_gdelt_stands_in_when_google_fails_and_says_so(session, settings):
    await make_source(session, "Search: Fed", source_type="search", config={"query": "Fed"})
    handler, _ = _sites(google=False)
    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert not report.failed
    (article,) = (await session.scalars(select(Article))).all()
    assert article.url == "https://www.example.com/fed"
    search = (await session.scalars(select(Source).where(Source.name == "Search: Fed"))).one()
    assert "Google News" in search.last_error and "Used GDELT instead" in search.last_error


async def test_newsapi_is_the_last_backup_and_only_with_a_key(session, settings):
    await make_source(session, "Search: Fed", source_type="search", config={"query": "Fed"})
    handler, seen = _sites(google=False, gdelt_ok=False)
    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert report.failed and "newsapi.org" not in seen, "no key, so not asked"
    assert "GDELT" in report.failed[0].error

    settings.newsapi_key = "k"
    async with mock_client(handler) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    assert not report.failed
    assert [a.title for a in (await session.scalars(select(Article))).all()] == ["From NewsAPI"]


# --- The article's own link ----------------------------------------------------------


def test_an_older_google_id_carries_the_address_itself():
    import base64

    raw = b"\x08\x13\x22\x1fhttps://www.example.com/story\xd2\x01\x00"
    article_id = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    assert links._from_id(article_id) == "https://www.example.com/story"


async def test_a_newer_google_link_is_traded_for_the_address():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text='<c-wiz data-n-a-sg="SIG" data-n-a-ts="1700000000"></c-wiz>')
        sent = parse_qs(request.content.decode())["f.req"][0]
        assert "AU_yqLNEW" in sent and "SIG" in sent and "1700000000" in sent
        inner = json.dumps(["garturlres", "https://www.nytimes.com/2026/10/05/business/fed.html", 1])
        return httpx.Response(200, text=")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None]]))

    async with mock_client(handler) as client:
        url = "https://news.google.com/rss/articles/AU_yqLNEW?oc=5"
        assert await links.resolve(client, url) == "https://www.nytimes.com/2026/10/05/business/fed.html"
        assert await links.resolve(client, "https://www.npr.org/x") == "https://www.npr.org/x"


async def test_a_link_google_will_not_trade_is_none():
    async with mock_client(lambda r: httpx.Response(200, text="<html>no signature</html>")) as client:
        assert await links.resolve(client, "https://news.google.com/rss/articles/AU_yqLX") is None


async def test_a_draft_from_google_links_to_the_article_or_says_it_cannot(session, settings, monkeypatch):
    from hub.curator import drafting
    from tests.curator.conftest import make_article

    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Fed holds", url="https://news.google.com/rss/articles/AU_yqLA")
    rules: dict = {}

    async def fake_write(ollama, article, credit, budget, examples, kind="article", **_):
        return type("R", (), {"headline": "Fed holds", "text": "The Fed held, according to Reuters."})(), []

    monkeypatch.setattr(drafting, "write_draft", fake_write)

    async def resolved(client, url):
        return "https://www.reuters.com/fed"

    monkeypatch.setattr(links, "resolve", resolved)
    ollama = type("O", (), {"client": None, "model": "m"})()
    post = await drafting.draft_for_article(session, ollama, settings, article, rules)
    assert post.link == "https://www.reuters.com/fed" and post.draft_note is None

    async def refused(client, url):
        return None

    monkeypatch.setattr(links, "resolve", refused)
    post = await drafting.draft_for_article(session, ollama, settings, article, rules, post=post)
    assert post.link == "https://www.reuters.com/fed", "a link already found is kept on a redraft"
    other = await make_article(session, source, "Second story", url="https://news.google.com/rss/articles/AU_yqLB")
    stuck = await drafting.draft_for_article(session, ollama, settings, other, rules)
    assert stuck.link is None and links.NEEDS_LINK_NOTE in stuck.draft_note


async def test_a_google_link_can_be_saved_but_not_sent(session, settings):
    from hub.curator import web
    from hub.curator.models import PublishedPost
    from hub.curator.posting import EditRejected, payload_for
    from tests.curator.conftest import make_article

    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Fed holds", url="https://news.google.com/rss/articles/AU_yqLA")
    post = PublishedPost(article_id=article.id, idempotency_key="k", status="draft", text="Words.",
                         platforms={"bluesky": {}})
    session.add(post)
    await session.commit()
    await session.refresh(post, ["article"])

    class Form(dict):
        def getlist(self, key):
            return ["bluesky"] if key == "platforms" else []

    await web._save_form(session, post, Form(text="Words.", link=""))
    try:
        await web._save_form(session, post, Form(text="Words.", link=""), sending=True)
        raise AssertionError("sent with Google's link")
    except EditRejected as exc:
        assert "Google News" in str(exc)
    try:
        payload_for(post)
        raise AssertionError("handed over with Google's link")
    except EditRejected:
        pass
    await web._save_form(session, post, Form(text="Words.", link="https://www.reuters.com/fed"), sending=True)
    assert payload_for(post)["link"] == "https://www.reuters.com/fed"
