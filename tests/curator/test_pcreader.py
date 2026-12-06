"""The PC's page reader, asked when a site refuses this app or sends too little."""

from __future__ import annotations

import json

import httpx
import pytest

from hub.core import netguard
from hub.curator import fulltext
from hub.curator.config import get_settings
from tests.curator.test_summaries import ARTICLE_HTML

URL = "https://www.theatlantic.com/ideas/2026/12/x/?gift=abc"
TOKEN = "reader-token"


@pytest.fixture(autouse=True)
def public(monkeypatch):
    async def resolve(host):
        return ["10.0.0.5"] if host.endswith(".internal") else ["151.101.1.1"]

    monkeypatch.setattr(netguard, "resolve_addresses", resolve)


def on(**extra):
    return get_settings().model_copy(update={"reader_url": "http://pc.test:11435",
                                             "reader_token": TOKEN, **extra})


def web(site_status=403, site_page="<p>Access denied.</p>", reader=None, asked=None):
    """The site and the PC's reader behind one fake transport. ``reader`` is the
    reader's answer (a dict, or an exception to raise)."""
    def handler(request: httpx.Request):
        if request.url.host == "pc.test":
            if asked is not None:
                asked.append((request.headers.get("authorization"), json.loads(request.content)))
            if isinstance(reader, Exception):
                raise reader
            status, body = reader if isinstance(reader, tuple) else (200, reader)
            return httpx.Response(status, json=body)
        return httpx.Response(site_status, text=site_page, headers={"content-type": "text/html"})
    return httpx.MockTransport(handler)


async def test_a_refused_page_is_read_by_the_pcs_chrome():
    asked = []
    text = await fulltext.fetch_text(URL, settings=on(), transport=web(
        reader={"status": 200, "url": URL, "html": ARTICLE_HTML}, asked=asked))
    assert "98 gigawatts" in text and "Paragraph 5." in text
    assert asked == [(f"Bearer {TOKEN}", {"url": URL})]


async def test_a_short_page_is_tried_in_chrome_too_but_a_404_is_not():
    asked = []
    text = await fulltext.fetch_text(URL, settings=on(), transport=web(
        site_status=200, reader={"status": 200, "url": URL, "html": ARTICLE_HTML}, asked=asked))
    assert "Paragraph 5." in text and len(asked) == 1
    asked.clear()
    with pytest.raises(fulltext.ArticleUnreadable, match="not found"):
        await fulltext.fetch_text(URL, settings=on(), transport=web(site_status=404, asked=asked))
    with pytest.raises(fulltext.ArticleUnreadable, match="not a public web page"):
        await fulltext.fetch_text("http://router.internal/a", settings=on(), transport=web(asked=asked))
    assert asked == [], "the PC is never asked about a missing page or a private address"


@pytest.mark.parametrize(("reader", "says"), [
    (httpx.ConnectError("refused"), "nothing is listening at pc.test:11435"),
    (httpx.ConnectTimeout("slow"), "the PC did not answer at pc.test:11435"),
    ((401, {"error": "wrong token"}), "refused the token"),
    ((502, {"error": "the page would not load (net::ERR_NAME_NOT_RESOLVED)"}), "ERR_NAME_NOT_RESOLVED"),
])
async def test_a_reader_that_cannot_help_says_why(reader, says):
    with pytest.raises(fulltext.ArticleUnreadable) as caught:
        await fulltext.fetch_text(URL, settings=on(), transport=web(reader=reader))
    message = str(caught.value)
    assert message.startswith("Couldn't read full article: The site refused (HTTP 403)")
    assert "The PC's page reader was asked too, but" in message and says in message
    assert message.endswith("summarise it yourself.")


async def test_chrome_refused_too_or_got_a_teaser():
    with pytest.raises(fulltext.ArticleUnreadable, match="refused the server and the PC's Chrome too"):
        await fulltext.fetch_text(URL, settings=on(), transport=web(
            reader={"status": 403, "url": URL, "html": "<p>Denied</p>"}))
    with pytest.raises(fulltext.ArticleUnreadable, match="read through the PC's Chrome, only a few lines"):
        await fulltext.fetch_text(URL, settings=on(), transport=web(
            reader={"status": 200, "url": URL, "html": "<p>Subscribe for the rest of this story, today only.</p>"}))


async def test_without_a_reader_the_refusal_says_what_to_do():
    with pytest.raises(fulltext.ArticleUnreadable) as caught:
        await fulltext.fetch_text(URL, settings=on(reader_url=""), transport=web())
    assert str(caught.value) == (
        "Couldn't read full article: the site refused (HTTP 403) -- a paywall, or a block on "
        "automated reading. Paste a gift link into the Link box, or summarise it yourself."
    )
    assert not fulltext.page_reader(on(reader_token=" ")).configured
