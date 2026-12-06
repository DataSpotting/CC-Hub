"""Summaries: the article read in full, a briefing in a chosen tone, and the
text cleared again a few hours later."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from hub.core import article_text as core_reader
from hub.core import netguard, tones
from hub.curator import drafting, export, fulltext, jobs, links, posting, scoring
from hub.curator.collection import get_state
from hub.curator.models import Article, PublishedPost
from tests.curator.conftest import NOW, make_article, make_source
from tests.curator.test_posts_page import LOCAL, _draft, fresh

PARAGRAPH = ("ERCOT now expects summer peak demand to reach 98 gigawatts by 2028, driven mostly by "
             "data centers and industrial projects that want grid connections faster than power "
             "plants are being built. ")
ARTICLE_HTML = (
    "<html><head><title>Grid</title></head><body><nav><p>Home | News | Sport | Weather | "
    "Opinion | Subscribe today</p></nav><article><h1>Grid</h1>"
    + "".join(f"<p>{PARAGRAPH}Paragraph {n}.</p>" for n in range(6))
    + "<p>Advertisement</p></article><footer><p>Copyright notice for the whole site, "
      "all rights reserved, terms apply.</p></footer></body></html>"
)


@pytest.fixture
def public(monkeypatch):
    """Every host resolves to a public address unless a test says otherwise."""
    async def resolve(host):
        return ["10.0.0.5"] if host.endswith(".internal") else ["93.184.216.34"]

    monkeypatch.setattr(netguard, "resolve_addresses", resolve)


def page(handler):
    return httpx.MockTransport(handler)


# --- reading the article ----------------------------------------------------------


def test_the_main_text_is_the_articles_paragraphs_not_the_page_around_them():
    text = core_reader.judge(core_reader.extract(ARTICLE_HTML), core_reader.DRAFT)
    assert "98 gigawatts" in text and "Paragraph 5." in text
    assert "Subscribe today" not in text and "Copyright" not in text and "Advertisement" not in text


def test_json_ld_article_body_is_used_and_a_paywall_mark_with_little_text_is_refused():
    body = PARAGRAPH * 10
    html = ('<script type="application/ld+json">' + json.dumps(
        {"@graph": [{"@type": "NewsArticle", "articleBody": body}]}) + "</script><p>Teaser only.</p>")
    assert core_reader.judge(core_reader.extract(html), core_reader.DRAFT).startswith("ERCOT now expects")

    walled = ('<script type="application/ld+json">' + json.dumps(
        {"@type": "NewsArticle", "isAccessibleForFree": "False"}) + "</script><article>"
        + f"<p>{PARAGRAPH}</p><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p></article>")
    with pytest.raises(fulltext.ArticleUnreadable) as caught:
        core_reader.judge(core_reader.extract(walled), core_reader.DRAFT)
    assert str(caught.value).startswith("Couldn't read full article: it is behind a paywall")


def test_a_subscription_notice_or_too_little_text_is_not_an_article():
    notice = f"<article><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p><p>Subscribe to continue reading this story today.</p></article>"
    with pytest.raises(fulltext.ArticleUnreadable, match="paywall"):
        core_reader.judge(core_reader.extract(notice), core_reader.DRAFT)
    with pytest.raises(fulltext.ArticleUnreadable, match="only a few lines"):
        core_reader.judge(core_reader.extract(f"<p>{PARAGRAPH}</p>"), core_reader.DRAFT)


async def test_a_refusal_is_couldnt_read_full_article(public):
    for status in (401, 402, 403, 451):
        transport = page(lambda request, status=status: httpx.Response(status, text="Subscribe"))
        with pytest.raises(fulltext.ArticleUnreadable) as caught:
            await fulltext.fetch_text("https://news.example.com/a", transport=transport)
        assert str(caught.value).startswith("Couldn't read full article")
        assert f"HTTP {status}" in str(caught.value)


async def test_only_public_addresses_are_fetched_redirects_included(public):
    asked = []

    def handler(request):
        asked.append(str(request.url))
        if request.url.host == "news.example.com":
            return httpx.Response(302, headers={"location": "http://router.internal/admin"})
        return httpx.Response(200, text=ARTICLE_HTML, headers={"content-type": "text/html"})

    with pytest.raises(fulltext.ArticleUnreadable, match="not a public web page"):
        await fulltext.fetch_text("https://news.example.com/a", transport=page(handler))
    assert asked == ["https://news.example.com/a"], "the private hop is never requested"
    for url in ("http://localhost:8080/", "https://news.example.com:8443/a", "file:///etc/passwd"):
        assert not await netguard.is_public(url)


def test_a_closing_pointer_to_a_link_is_left_off_so_the_article_does_not_look_cut():
    # NASA's pages end "To learn more about NASA's Artemis program, visit:" and then
    # the link in a line of its own, too short to keep (a real page, 2026-12-04);
    # the pointing sentence closes a long paragraph of the article's own.
    html = ("<article>" + "".join(f"<p>{PARAGRAPH}Paragraph {n}.</p>" for n in range(6))
            + "<p>The team will keep testing smaller antennas. To learn more about NASA\u2019s "
              "Artemis program, visit:</p>"
            + '<p><a href="https://www.nasa.gov/artemis">https://www.nasa.gov/artemis</a></p></article>')
    text = core_reader.judge(core_reader.extract(html), core_reader.DRAFT)
    assert text.endswith("The team will keep testing smaller antennas.") and "visit:" not in text
    assert core_reader._without_dangling(["A whole sentence of the story.", "Read more:"]) == ["A whole sentence of the story."]
    assert "does not make it incomplete" in drafting.summary_system("NASA", 500, "neutral")


async def test_a_name_that_cannot_be_looked_up_says_so_rather_than_not_public(monkeypatch):
    async def no_dns(host):
        raise OSError(-2, "Name or service not known")

    monkeypatch.setattr(netguard, "resolve_addresses", no_dns)
    with pytest.raises(fulltext.ArticleUnreadable, match=r"www\.nasa\.gov could not be looked up"):
        await fulltext.fetch_text("https://www.nasa.gov/a", transport=page(lambda r: httpx.Response(200)))


async def test_the_text_is_fetched_once_kept_and_read_from_the_pasted_link(session, public, monkeypatch):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Grid", url="https://news.google.com/rss/articles/AU_x")
    asked = []

    async def resolved(client, url):
        asked.append(url)
        return "https://www.reuters.com/grid"

    async def fetch(url, **_):
        asked.append(url)
        return f"Text from {url}"

    monkeypatch.setattr(links, "resolve", resolved)
    monkeypatch.setattr(fulltext, "fetch_text", fetch)
    async with httpx.AsyncClient() as client:
        assert await fulltext.text_for(session, client, article, now=NOW) == "Text from https://www.reuters.com/grid"
        assert await fulltext.text_for(session, client, article, now=NOW) == "Text from https://www.reuters.com/grid"
        assert asked == ["https://news.google.com/rss/articles/AU_x", "https://www.reuters.com/grid"], \
            "a second tone reads the kept text: no trip to Google or the site"
        pasted = await fulltext.text_for(session, client, article, "https://gift.example.com/grid", now=NOW)
    assert pasted == "Text from https://gift.example.com/grid"

    async def refused(client, url):
        return None

    monkeypatch.setattr(links, "resolve", refused)
    other = await make_article(session, source, "Other", url="https://news.google.com/rss/articles/AU_y")
    async with httpx.AsyncClient() as client:
        with pytest.raises(fulltext.ArticleUnreadable, match="Link box"):
            await fulltext.text_for(session, client, other, now=NOW)


async def test_kept_text_is_cleared_after_an_hour_by_the_six_hourly_prune(session, db, monkeypatch):
    monkeypatch.setattr(jobs.database, "sessionmaker", lambda: db)
    source = await make_source(session, "Reuters", source_type="publisher")
    old = await make_article(session, source, "Old")
    new = await make_article(session, source, "New")
    for article, at in ((old, NOW - timedelta(hours=2)), (new, NOW - timedelta(minutes=20))):
        article.full_text, article.full_text_url, article.full_text_at = "Text.", "https://x.example/a", at
    old_id, new_id = old.id, new.id
    await session.commit()

    assert await jobs.prune_text_if_due(now=NOW) == 1
    rows = dict((await session.execute(
        select(Article.id, Article.full_text).execution_options(populate_existing=True))).all())
    assert rows[old_id] is None and rows[new_id] == "Text.", "text still being drafted from is left"
    assert (await get_state(session, fulltext.LAST_PRUNE_KEY))["cleared"] == 1
    assert await jobs.prune_text_if_due(now=NOW + timedelta(hours=5)) is None, "ran within six hours"
    assert await jobs.prune_text_if_due(now=NOW + timedelta(hours=6, minutes=1)) == 1


async def test_the_text_prune_is_on_a_fixed_six_hour_schedule(settings):
    scheduler = jobs.CuratorScheduler(settings)
    scheduler.start()
    try:
        job = scheduler.scheduler.get_job("text-prune")
        assert job is not None and "*/6" in str(job.trigger)
    finally:
        scheduler.shutdown()


# --- writing the summary ------------------------------------------------------------


class FakeOllama:
    model = "test-model"
    client = None

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts: list[list[dict]] = []

    async def chat(self, messages, schema):
        self.prompts.append([dict(m) for m in messages])
        return json.dumps(self.replies.pop(0))


def reply(text, complete=True):
    return {"headline": "Grid strain ahead", "text": text, "complete": complete}


GOOD = ("ERCOT expects peak demand near 98 gigawatts by 2028, according to Reuters. Most of it comes "
        "from data centers seeking connections faster than plants are built.")


def test_every_tone_has_a_label_and_an_emotion_keeps_the_facts_neutral():
    assert set(tones.STYLES) == {"neutral", "bottom_line", "plain"}
    assert set(tones.EMOTIONS) == {"sad", "angry", "happy", "hopeful", "worried", "surprised"}
    assert "never suggest the outlet" in tones.instruction("angry")
    assert "never suggest the outlet" not in tones.instruction("plain")
    assert tones.normalise("furious") == "neutral"


def test_a_summary_must_be_prose_and_use_only_the_articles_numbers():
    source = "Demand could reach 98 gigawatts by 2028, up from 85.5 gigawatts, at a cost of $1,200 million."
    ok = drafting.DraftReply("h", "Demand may hit 98 gigawatts by 2028 at $1,200 million, according to Reuters.")
    assert drafting.summary_problems(ok, "Reuters", 500, source) == []
    listy = drafting.DraftReply("h", "Key points:\n- Demand rises, according to Reuters.\n- Costs rise.")
    assert any("not a list" in p for p in drafting.summary_problems(listy, "Reuters", 500, source))
    invented = drafting.DraftReply("h", "Demand rises 15 percent by 2028, according to Reuters.")
    assert any("15" in p for p in drafting.summary_problems(invented, "Reuters", 500, source))


async def test_the_prompt_has_the_tone_the_style_note_and_the_whole_article(session):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Grid")
    await drafting.save_style_note(session, "Say Texans, not residents.")
    ollama = FakeOllama(reply(GOOD))
    text, problems = await drafting.write_draft(
        ollama, article, "Reuters", 500, ["An earlier summary."], "summary",
        tone="worried", note=await drafting.style_note(session), full_text=PARAGRAPH * 3,
    )
    assert text.text == GOOD and problems == []
    system, user = ollama.prompts[0][0]["content"], ollama.prompts[0][1]["content"]
    assert tones.instruction("worried") in system and "Say Texans, not residents." in system
    assert "never as a list of highlights" in system and "At most 500 characters" in system
    assert "An earlier summary." in system and PARAGRAPH in user


async def test_the_model_saying_it_got_a_teaser_is_couldnt_read(session):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Grid")
    with pytest.raises(fulltext.ArticleUnreadable, match="only part of the article"):
        await drafting.write_draft(FakeOllama(reply(GOOD, complete=False)), article, "Reuters", 500, [],
                                   "summary", tone="neutral", full_text=PARAGRAPH * 3)
    # A long article the code found no paywall in is summarised whatever the model
    # thinks: it called NASA's whole 5,000-character article partial.
    long_text = PARAGRAPH * 20
    assert len(long_text) >= fulltext.PAYWALL_TRUST
    text, problems = await drafting.write_draft(FakeOllama(reply(GOOD, complete=False)), article, "Reuters",
                                                500, [], "summary", tone="neutral", full_text=long_text)
    assert text.text == GOOD and problems == []


async def test_an_invented_number_gets_one_correction_round(session):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Grid")
    ollama = FakeOllama(reply(GOOD.replace("98", "99")), reply(GOOD))
    text, problems = await drafting.write_draft(ollama, article, "Reuters", 500, [], "summary",
                                                full_text=PARAGRAPH * 3)
    assert problems == [] and text.text == GOOD
    assert "99" in ollama.prompts[1][-1]["content"]


async def test_a_summary_is_drafted_in_its_tone_and_threads_where_too_long(session, settings, monkeypatch):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Grid")

    async def text(session, client, article, link=None, **_):
        return PARAGRAPH * 3

    monkeypatch.setattr(fulltext, "text_for", text)
    post = await drafting.draft_for_article(session, FakeOllama(reply(GOOD)), settings, article, {},
                                            kind="summary", tone="hopeful")
    assert (post.kind, post.tone, post.text, post.draft_note) == ("summary", "hopeful", GOOD, None)
    assert post.thread["auto"] is True, "500 characters go out as a thread on Bluesky"
    await session.refresh(post, ["article"])
    assert posting.payload_for(post)["summary_tone"] == "hopeful"
    assert export._post(post, None, {})["summary_tone"] == "hopeful"


async def test_an_unreadable_article_leaves_an_empty_summary_with_the_reason(web, session, monkeypatch, ollama_on):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Grid")
    article_id = article.id

    async def unreadable(session, client, article, link=None, **_):
        raise fulltext.ArticleUnreadable("the site refused (HTTP 403).")

    monkeypatch.setattr(fulltext, "text_for", unreadable)
    response = await web.post(f"/articles/{article_id}/draft", data={"kind": "summary", "tone": "sad"},
                              headers=LOCAL)
    location = response.headers["location"]
    assert "Couldn" in location and "read+full+article" in location
    post = (await session.scalars(select(PublishedPost).where(PublishedPost.article_id == article_id))).one()
    assert post.kind == "summary" and post.tone == "sad" and post.text == ""
    assert post.draft_note.startswith("Couldn't read full article")
    assert f"#p{post.id}" in location


async def test_redraft_reads_the_pasted_link_in_the_tone_picked(web, session, monkeypatch, ollama_on):
    post = await _draft(session, text="", kind="summary", tone="neutral")
    post_id = post.id
    seen = {}

    async def text(session, client, article, link=None, **_):
        seen["link"] = link
        return PARAGRAPH * 3

    async def write(ollama, article, credit, budget, examples, kind="article", **kw):
        seen["tone"] = kw.get("tone")
        return drafting.DraftReply("Grid", "Demand nears 98 gigawatts by 2028, according to Reuters."), []

    monkeypatch.setattr(fulltext, "text_for", text)
    monkeypatch.setattr(drafting, "write_draft", write)
    response = await web.post(f"/posts/{post_id}/redraft",
                              data={"kind": "summary", "tone": "angry", "link": "https://gift.example.com/a"},
                              headers=LOCAL)
    assert "Redrafted" in response.headers["location"]
    assert seen == {"link": "https://gift.example.com/a", "tone": "angry"}
    assert (await fresh(session, post_id)).tone == "angry"


async def test_the_pages_offer_the_tones_and_the_style_note(web, session):
    source = await make_source(session, "Reuters", source_type="publisher")
    await make_article(session, source, "Grid")
    await _draft(session, kind="summary", tone="worried")
    articles = (await web.get("/?days=0")).text
    assert 'name="tone"' in articles and "Bottom line first" in articles and "Surprised" in articles
    posts = (await web.get("/posts")).text
    assert '<option value="worried" selected>' in posts and "summary · Worried" in posts
    await web.post("/settings/style-note", data={"style_note": "End on what happens next."}, headers=LOCAL)
    assert "End on what happens next." in (await web.get("/posts")).text


def test_a_long_prompt_asks_for_a_context_window_that_fits():
    assert scoring.context_for([{"content": "short"}]) is None
    assert scoring.context_for([{"content": "x" * 20_000}]) == 8192
    assert scoring.context_for([{"content": "x" * 1_000_000}]) == scoring.MAX_CONTEXT
