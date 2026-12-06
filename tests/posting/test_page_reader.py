"""The PC's page reader, asked by "Summarise this link" when a site refuses this app."""

from __future__ import annotations

import json

import httpx
import pytest

from hub.core import netguard
from hub.posting.config import settings
from hub.posting.services import article_text
from tests.posting.test_summary import ARTICLE_HTML

URL = "https://www.theatlantic.com/ideas/2026/12/x/?gift=abc"
TOKEN = "reader-token"


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    async def resolve(host):
        return ["10.0.0.5"] if host.endswith(".internal") else ["151.101.1.1"]

    monkeypatch.setattr(netguard, "resolve_addresses", resolve)
    monkeypatch.setattr(settings, "reader_url", "http://pc.test:11435/")
    monkeypatch.setattr(settings, "reader_token", TOKEN)


def web(site_status=403, reader=None, asked=None):
    def handler(request: httpx.Request):
        if request.url.host == "pc.test":
            if asked is not None:
                asked.append((request.headers.get("authorization"), json.loads(request.content)))
            if isinstance(reader, Exception):
                raise reader
            status, body = reader if isinstance(reader, tuple) else (200, reader)
            return httpx.Response(status, json=body)
        return httpx.Response(site_status, text="<p>Access denied.</p>", headers={"content-type": "text/html"})
    return httpx.MockTransport(handler)


async def test_a_refused_page_is_read_by_the_pcs_chrome_with_its_outlet():
    asked = []
    article = await article_text.read(URL, transport=web(
        reader={"status": 200, "url": URL, "html": ARTICLE_HTML}, asked=asked))
    assert article.outlet == "The Texas Tribune" and "Paragraph 5." in article.text and article.url == URL
    assert asked == [(f"Bearer {TOKEN}", {"url": URL})]


async def test_the_pc_is_never_asked_about_a_missing_page_or_a_private_address():
    asked = []
    with pytest.raises(article_text.ArticleUnreadable, match="not found"):
        await article_text.read(URL, transport=web(site_status=404, asked=asked))
    with pytest.raises(article_text.ArticleUnreadable, match="not a public web page"):
        await article_text.read("http://router.internal/a", transport=web(asked=asked))
    assert asked == []


@pytest.mark.parametrize(("reader", "says"), [
    (httpx.ConnectError("refused"), "nothing is listening at pc.test:11435"),
    (httpx.ConnectTimeout("slow"), "the PC did not answer at pc.test:11435"),
    ((401, {"error": "wrong token"}), "refused the token"),
    ((504, {"error": "the page did not finish loading in 75 seconds"}), "did not finish loading"),
])
async def test_a_reader_that_cannot_help_says_why(reader, says):
    with pytest.raises(article_text.ArticleUnreadable) as caught:
        await article_text.read(URL, transport=web(reader=reader))
    message = str(caught.value)
    assert message.startswith("Couldn't read full article: The site refused (HTTP 403)")
    assert "The PC's page reader was asked too, but" in message and says in message


async def test_chrome_refused_too_or_without_a_reader_the_old_advice(monkeypatch):
    with pytest.raises(article_text.ArticleUnreadable, match="refused the server and the PC's Chrome too"):
        await article_text.read(URL, transport=web(reader={"status": 403, "url": URL, "html": "<p>No</p>"}))
    monkeypatch.setattr(settings, "reader_token", "")
    assert not article_text.page_reader().configured
    with pytest.raises(article_text.ArticleUnreadable) as caught:
        await article_text.read(URL, transport=web())
    assert str(caught.value).endswith("a block on automated reading. Try a gift link, or write the summary yourself.")
