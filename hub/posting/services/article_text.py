"""Compose's binding of the hub's article reader (``hub.core.article_text``).

"Summarise this link" reads the page first: a summary written from a headline would be mostly
invented. The rules -- Google News links traded for the article's own, public addresses only,
anything less than the whole article an error starting "Couldn't read full article", the PC's
Chrome asked when a site refuses this app -- are the core's, shared with the curator's Draft a
summary. What is Compose's own: the wording (there is no Link box here) and that nothing is
stored -- the text lives for the one request.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from hub.core import article_text as reader
from hub.core import pagereader
from hub.core.article_text import PAYWALL_TRUST, UNREADABLE, ArticleUnreadable  # noqa: F401
from hub.posting.config import settings


@dataclass
class Article:
    url: str
    text: str
    #: The outlet's own name (og:site_name), else the host without "www.".
    outlet: str
    title: str = ""


def page_reader() -> pagereader.Reader:
    return pagereader.Reader(settings.reader_url, settings.reader_token)


async def read(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> Article:
    """The article at ``url`` (a Google News link traded for its own first).
    Raises ArticleUnreadable."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ArticleUnreadable("give the article's web address (http:// or https://).")
    if reader.is_google_news(url):
        async with httpx.AsyncClient(transport=transport) as client:
            resolved = await reader.resolve_google(client, url)
        if not resolved:
            raise ArticleUnreadable(
                "Google News would not give the article's own address. Open the story and paste "
                "its own address instead."
            )
        url = resolved
    page = await reader.read_page(url, reader.COMPOSE, reader=page_reader(), transport=transport)
    return Article(url=page.url, text=page.text, outlet=page.outlet, title=page.extracted.title)
