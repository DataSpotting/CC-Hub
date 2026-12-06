"""Google News search, as the RSS feed Google publishes for any search.

Free, no key, up to the minute -- the default way a topic's search runs
(``collection._search``). Each item names its outlet in ``<source>``, so an
article is credited to the publisher, as NewsAPI's were. Two catches:

* Titles carry " - Publisher" at the end; it is taken off here.
* The link is Google's (``news.google.com/rss/articles/...``), which a reader
  can open but which should not go out in a post. ``curator.links`` works out
  the article's own address when a post is drafted from it.

Google offers these feeds for news readers rather than as an API, so a
collection run asks once per search and only for the last day.
"""

from __future__ import annotations

from urllib.parse import urlencode

import feedparser
import httpx

from hub.curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedArticle,
    CollectorError,
)
from hub.curator.collectors.rss import entry_time

ENDPOINT = "https://news.google.com/rss/search"
#: Google's own search operator: only the last day.
WINDOW = "when:1d"


def search_url(query: str, window: str = WINDOW) -> str:
    params = {"q": f"{query} {window}", "hl": "en-US", "gl": "US", "ceid": "US:en"}
    return f"{ENDPOINT}?{urlencode(params)}"


async def search(
    client: httpx.AsyncClient, query: str, window: str = WINDOW
) -> list[CollectedArticle]:
    try:
        response = await client.get(
            search_url(query, window),
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not reach Google News: {exc.__class__.__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise CollectorError(f"Google News answered HTTP {response.status_code}.")
    parsed = feedparser.parse(response.content)
    if parsed.bozo and not parsed.entries:
        raise CollectorError(f"Google News sent something that is not a feed: {getattr(parsed, 'bozo_exception', '')}")
    return parse_entries(parsed.entries)


def parse_entries(entries) -> list[CollectedArticle]:
    articles: list[CollectedArticle] = []
    for entry in entries:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        publisher = ((entry.get("source") or {}).get("title") or "").strip() or None
        if not title or not link:
            continue
        if publisher and title.endswith(f" - {publisher}"):
            title = title[: -len(publisher) - 3].rstrip()
        articles.append(
            CollectedArticle(
                title=title,
                url=link,
                # Google's description is the headline again as a link; useless.
                summary=None,
                published_at=entry_time(entry),
                publisher=publisher,
            )
        )
    return articles
