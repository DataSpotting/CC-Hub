"""Compose's "Summarise this link": the article read in full, a briefing in a
chosen tone, and the tone kept with the post for the metrics app."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import ScheduledPost
from hub.posting.services import article_text, ollama, summary, summary_tones
from tests.posting import test_ab_wording, test_curator, test_export

client = test_ab_wording.client
registered = test_curator.registered

PARAGRAPH = ("ERCOT now expects summer peak demand to reach 98 gigawatts by 2028, driven mostly by "
             "data centers and industrial projects that want grid connections faster than power "
             "plants are being built. ")
ARTICLE_HTML = (
    '<html><head><title>Grid strain | Texas Tribune</title>'
    '<meta property="og:site_name" content="The Texas Tribune"></head><body>'
    "<nav><p>Home | News | Politics | Weather | Opinion | Subscribe today</p></nav><article>"
    + "".join(f"<p>{PARAGRAPH}Paragraph {n}.</p>" for n in range(6))
    + "</article><footer><p>Copyright notice for the whole site, all rights reserved.</p></footer></body></html>"
)
GOOD = ("ERCOT expects peak demand near 98 gigawatts by 2028, according to The Texas Tribune. Most of it "
        "comes from data centers seeking connections faster than plants are built.")
TAGS = test_ab_wording.TAGS


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(settings, "ollama_url", "http://pc.local:11434")
    monkeypatch.setattr(settings, "ollama_model", "gemma3:12b")

    async def resolve(host):
        return ["10.0.0.5"] if host.endswith(".internal") else ["93.184.216.34"]

    monkeypatch.setattr(article_text, "resolve_addresses", resolve)


def web(replies: list[dict] | None = None, seen: list | None = None, page: str = ARTICLE_HTML, status: int = 200):
    """Ollama on the PC and the article's site, behind one fake transport."""
    replies = list(replies or [])

    def handler(request: httpx.Request):
        if request.url.host == "pc.local":
            if request.url.path == "/api/tags":
                return httpx.Response(200, json=TAGS)
            body = json.loads(request.content)
            if seen is not None:
                seen.append(body)
            return httpx.Response(200, json={"message": {"content": json.dumps(replies.pop(0))}})
        return httpx.Response(status, text=page, headers={"content-type": "text/html; charset=utf-8"})
    return httpx.MockTransport(handler)


def reply(text, complete=True):
    return {"headline": "Grid strain", "text": text, "complete": complete}


# --- reading the article -----------------------------------------------------------


async def test_the_article_its_outlet_and_only_its_paragraphs_are_read():
    article = await article_text.read("https://www.texastribune.org/grid", transport=web())
    assert article.outlet == "The Texas Tribune" and "Paragraph 5." in article.text
    assert "Subscribe today" not in article.text and "Copyright" not in article.text


async def test_a_paywall_or_refusal_is_couldnt_read_full_article():
    with pytest.raises(article_text.ArticleUnreadable) as caught:
        await article_text.read("https://news.example.com/a", transport=web(status=403))
    assert str(caught.value).startswith("Couldn't read full article: the site refused (HTTP 403)")
    walled = ('<script type="application/ld+json">{"@type": "NewsArticle", "isAccessibleForFree": false}</script>'
              f"<article><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p><p>{PARAGRAPH}</p></article>")
    with pytest.raises(article_text.ArticleUnreadable, match="behind a paywall"):
        await article_text.read("https://news.example.com/a", transport=web(page=walled))
    with pytest.raises(article_text.ArticleUnreadable, match="only a few lines"):
        await article_text.read("https://news.example.com/a", transport=web(page=f"<p>{PARAGRAPH}</p>"))


def test_a_closing_pointer_to_a_link_is_left_off_so_the_article_does_not_look_cut():
    # NASA's pages end "To learn more about NASA's Artemis program, visit:" and then
    # the link in a line of its own, too short to keep (a real page, 2026-12-04);
    # the pointing sentence closes a long paragraph of the article's own.
    html = ("<article>" + "".join(f"<p>{PARAGRAPH}Paragraph {n}.</p>" for n in range(6))
            + "<p>The team will keep testing smaller antennas. To learn more about NASA\u2019s "
              "Artemis program, visit:</p>"
            + '<p><a href="https://www.nasa.gov/artemis">https://www.nasa.gov/artemis</a></p></article>')
    text = article_text.judge(article_text.extract(html))
    assert text.endswith("The team will keep testing smaller antennas.") and "visit:" not in text
    assert article_text._without_dangling(["A whole sentence of the story.", "Read more:"]) == ["A whole sentence of the story."]
    assert "does not make it incomplete" in summary.system_prompt("NASA", "neutral", [])


async def test_a_name_that_cannot_be_looked_up_says_so_rather_than_not_public(monkeypatch):
    async def no_dns(host):
        raise OSError(-2, "Name or service not known")

    monkeypatch.setattr(article_text, "resolve_addresses", no_dns)
    with pytest.raises(article_text.ArticleUnreadable, match=r"www\.nasa\.gov could not be looked up"):
        await article_text.read("https://www.nasa.gov/a", transport=httpx.MockTransport(lambda r: httpx.Response(200)))


async def test_only_public_addresses_are_fetched_redirects_included():
    asked = []

    def handler(request):
        asked.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://router.internal/admin"})

    with pytest.raises(article_text.ArticleUnreadable, match="not a public web page"):
        await article_text.read("https://news.example.com/a", transport=httpx.MockTransport(handler))
    assert asked == ["https://news.example.com/a"]
    assert not await article_text.is_public("http://localhost:8080/")
    assert not await article_text.is_public("https://news.example.com:8443/a")


async def test_an_old_google_news_link_is_traded_for_the_articles_own():
    google_id = base64.urlsafe_b64encode(b"\x08\x13\x22\x1ehttps://www.texastribune.org/grid\xd2\x01").decode().rstrip("=")
    asked = []

    def handler(request):
        asked.append(request.url.host)
        return httpx.Response(200, text=ARTICLE_HTML, headers={"content-type": "text/html"})

    article = await article_text.read(f"https://news.google.com/rss/articles/{google_id}",
                                      transport=httpx.MockTransport(handler))
    assert article.url == "https://www.texastribune.org/grid" and asked == ["www.texastribune.org"]


# --- writing it --------------------------------------------------------------------


def test_the_tones_match_the_curators_keys():
    assert list(summary_tones.STYLES) == ["neutral", "bottom_line", "plain"]
    assert list(summary_tones.EMOTIONS) == ["sad", "angry", "happy", "hopeful", "worried", "surprised"]
    assert "never suggest the outlet" in summary_tones.instruction("angry")


def test_what_a_summary_must_hold():
    source = "Demand could reach 98 gigawatts by 2028."
    assert summary.problems(GOOD.replace("The Texas Tribune", "Reuters"), "Reuters", source) == []
    wrong = summary.problems("- Demand hits 99 gigawatts #grid https://x.test", "Reuters", source)
    assert any("according to Reuters" in p for p in wrong)
    assert any("not a list" in p for p in wrong) and any("99" in p for p in wrong)
    assert any("link" in p for p in wrong) and any("hashtags" in p for p in wrong)
    assert any("limit is 500" in p for p in summary.problems("x" * 501 + " according to Reuters", "Reuters", ""))


async def test_a_summary_in_the_tone_picked_with_earlier_ones_as_examples(session):
    session.add(ScheduledPost(source="manual", content_type="custom_text", custom_text="An earlier worried one.",
                              platforms={"bluesky": {}}, scheduled_time=datetime(2099, 1, 1), status="pending",
                              options={"summary_tone": "worried"}))
    session.add(ScheduledPost(source="manual", content_type="custom_text", custom_text="A hopeful one.",
                              platforms={"bluesky": {}}, scheduled_time=datetime(2099, 1, 1), status="pending",
                              options={"summary_tone": "hopeful"}))
    await session.commit()
    seen = []
    result = await summary.summarise(session, "https://www.texastribune.org/grid", "worried", model=None,
                                     transport=web([reply(GOOD)], seen))
    assert (result.text, result.tone, result.outlet, result.model) == (GOOD, "worried", "The Texas Tribune", "gemma3:12b")
    system, user = seen[0]["messages"][0]["content"], seen[0]["messages"][1]["content"]
    assert summary_tones.instruction("worried") in system and "never as a list of highlights" in system
    assert "An earlier worried one." in system and "A hopeful one." not in system
    assert PARAGRAPH.strip() in user
    assert seen[0]["options"]["temperature"] == 0.4


async def test_the_model_saying_it_got_a_teaser_is_couldnt_read(session):
    with pytest.raises(article_text.ArticleUnreadable, match="only part of the article"):
        await summary.summarise(session, "https://www.texastribune.org/grid", "neutral", model=None,
                                transport=web([reply(GOOD, complete=False)]))
    # A long article the code found no paywall in is summarised whatever the model thinks.
    long_page = "<article>" + "".join(f"<p>{PARAGRAPH}Paragraph {n}.</p>" for n in range(20)) + "</article>"
    result = await summary.summarise(session, "https://www.texastribune.org/grid", "neutral", model=None,
                                     transport=web([reply(GOOD.replace("The Texas Tribune", "texastribune.org"),
                                                          complete=False)], page=long_page))
    assert result.outlet == "texastribune.org" and "98 gigawatts" in result.text


async def test_an_invented_number_gets_one_correction_then_a_refusal(session):
    bad = reply(GOOD.replace("98", "99"))
    seen = []
    result = await summary.summarise(session, "https://www.texastribune.org/grid", None, model=None,
                                     transport=web([bad, reply(GOOD)], seen))
    assert result.text == GOOD and result.tone == "neutral" and "99" in seen[1]["messages"][-1]["content"]
    with pytest.raises(ValueError, match="could not keep to the rules"):
        await summary.summarise(session, "https://www.texastribune.org/grid", None, model=None,
                                transport=web([bad, bad]))


def test_a_long_prompt_asks_for_a_context_window_that_fits():
    assert ollama.context_for([{"content": "short"}]) is None
    assert ollama.context_for([{"content": "x" * 20_000}]) == 8192


# --- the page, the post and the hand-off ----------------------------------------------


async def test_the_endpoint_fills_the_box_or_says_why_not(client, monkeypatch):
    test_ab_wording._route_ollama_through(monkeypatch, web([reply(GOOD)]))

    async def read(url, transport=None):
        return article_text.Article(url=url, text=PARAGRAPH * 8, outlet="The Texas Tribune", title="Grid")

    monkeypatch.setattr(article_text, "read", read)
    answer = await client.post("/api/compose/summarise", json={"url": "https://www.texastribune.org/grid", "tone": "angry"})
    assert answer.status_code == 200
    assert answer.json()["text"] == GOOD and answer.json()["tone_label"] == "Angry"

    async def walled(url, transport=None):
        raise article_text.ArticleUnreadable("the site refused (HTTP 402).")

    monkeypatch.setattr(article_text, "read", walled)
    answer = await client.post("/api/compose/summarise", json={"url": "https://x.test/a", "tone": "sad"})
    assert answer.status_code == 422 and answer.json()["error"].startswith("Couldn't read full article")


async def test_compose_offers_it_with_ollama_and_keeps_the_tone_on_the_post(client, session, monkeypatch):
    page = (await client.get("/compose")).text
    assert 'id="summarise-run"' in page and "Bottom line first" in page and 'label="Emotion"' in page
    for tone in ("hopeful", "furious"):
        await client.post("/compose", data={
            "content_type": "custom_text", "platforms": "mastodon", "scheduled_time": "2099-01-05T09:00",
            "custom_text": f"{tone}: {GOOD}", "summary_tone": tone,
        })
    await session.rollback()
    posts = (await session.execute(select(ScheduledPost).order_by(ScheduledPost.id))).scalars().all()
    assert [(p.options or {}).get("summary_tone") for p in posts] == ["hopeful", None], "an unknown tone is dropped"
    monkeypatch.setattr(settings, "ollama_url", "")
    assert 'id="summarise-run"' not in (await client.get("/compose")).text


async def test_a_curator_summary_keeps_its_tone(engine, monkeypatch, registered, session):
    from httpx import ASGITransport, AsyncClient

    from hub.posting import main as app_main

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(settings, "curator_api_token", test_curator.TOKEN)
    monkeypatch.setattr(settings, "metrics_api_token", test_export.TOKEN)
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver") as c:
        for tone in ("worried", "nonsense"):
            answer = await c.post("/api/curator/posts", headers=test_curator.AUTH, json=test_curator.body(
                idempotency_key=uuid.uuid4().hex, link=None, text=GOOD, summary_tone=tone,
                platforms={"mastodon": {}}))
            assert answer.status_code in (200, 201), answer.text
    await session.rollback()
    posts = (await session.execute(select(ScheduledPost).order_by(ScheduledPost.id))).scalars().all()
    assert [(p.options or {}).get("summary_tone") for p in posts] == ["worried", None]

    from hub.posting.routes import export
    assert export._summary_tone(posts[0].options) == "worried" and export._summary_tone(None) is None
