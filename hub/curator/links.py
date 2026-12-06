"""Turning a Google News link into the article's own address.

Google News feed items link to ``news.google.com/rss/articles/<id>``, which
opens the article in a browser but should not be what a post links to. Older
ids carry the address inside them (base64); newer ones have to be asked of
Google: the article page holds a signature and a timestamp, and Google's own
page script trades those for the address. That exchange is undocumented and
may change, so a failure is never fatal: the draft says the link still needs
the article's own address, and the operator pastes it in.

Done when a post is drafted, not at collection, so it costs two requests per
story worth drafting rather than per article collected.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from urllib.parse import urlsplit

import httpx

from hub.curator.collectors.base import TIMEOUT_SECONDS, USER_AGENT

logger = logging.getLogger(__name__)

GOOGLE_HOST = "news.google.com"
ARTICLE_PAGE = "https://news.google.com/rss/articles/{id}"
EXCHANGE = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
NEEDS_LINK_NOTE = (
    "The link is Google News's, not the article's own: open it, copy the "
    "article's address and paste it into this post before approving."
)

_SIGNATURE = re.compile(r'data-n-a-sg="([^"]+)"')
_TIMESTAMP = re.compile(r'data-n-a-ts="([^"]+)"')
_EMBEDDED = re.compile(rb"https?://[\x21-\x7e]+")


def is_google_news(url: str | None) -> bool:
    parts = urlsplit(url or "")
    return (parts.hostname or "").lower() == GOOGLE_HOST and "/articles/" in parts.path


def _article_id(url: str) -> str | None:
    path = urlsplit(url).path
    tail = path.split("/articles/", 1)[1] if "/articles/" in path else ""
    return tail.split("/")[0] or None


def _from_id(article_id: str) -> str | None:
    """The address carried in an older id, if this is one."""
    try:
        raw = base64.urlsafe_b64decode(article_id + "=" * (-len(article_id) % 4))
    except (binascii.Error, ValueError):
        return None
    match = _EMBEDDED.search(raw)
    if not match:
        return None
    url = match.group(0).decode("ascii", "ignore")
    return url if not is_google_news(url) and urlsplit(url).hostname else None


async def resolve(client: httpx.AsyncClient, url: str) -> str | None:
    """The article's own address, or None if Google would not say."""
    if not is_google_news(url):
        return url
    article_id = _article_id(url)
    if not article_id:
        return None
    embedded = _from_id(article_id)
    if embedded:
        return embedded
    try:
        page = await client.get(
            ARTICLE_PAGE.format(id=article_id),
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        signature = _SIGNATURE.search(page.text)
        timestamp = _TIMESTAMP.search(page.text)
        if page.status_code >= 400 or not signature or not timestamp:
            return None
        request = [
            "Fbv4je",
            '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,'
            'null,null,0,1],"X","X",1,[1,1,1],1,1,null,0,0,null,0],'
            f'"{article_id}",{timestamp.group(1)},"{signature.group(1)}"]',
        ]
        answer = await client.post(
            EXCHANGE,
            data={"f.req": json.dumps([[request]])},
            headers={"User-Agent": USER_AGENT,
                     "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            timeout=TIMEOUT_SECONDS,
        )
        if answer.status_code >= 400:
            return None
        body = json.loads(answer.text.split("\n\n", 1)[1])
        resolved = json.loads(body[0][2])[1]
    except (httpx.HTTPError, ValueError, IndexError, TypeError, KeyError) as exc:
        logger.info("Could not resolve the Google News link %s: %s", url, exc)
        return None
    if isinstance(resolved, str) and resolved.startswith(("http://", "https://")) and not is_google_news(resolved):
        return resolved
    return None
