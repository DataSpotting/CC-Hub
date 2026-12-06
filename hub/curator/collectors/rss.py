"""RSS and Atom feeds, parsed with feedparser.

The feed is downloaded with httpx rather than by handing feedparser the URL:
feedparser's own fetch has no timeout by default, ignores the proxy settings
httpx honours, and cannot be pointed at a mock transport in tests.
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime

import feedparser
import httpx

from hub.curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedArticle,
    CollectorError,
)


async def fetch_feed(client: httpx.AsyncClient, url: str) -> list[CollectedArticle]:
    try:
        response = await client.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not fetch the feed: {exc.__class__.__name__}: {exc}") from exc

    if response.status_code >= 400:
        raise CollectorError(f"The feed answered HTTP {response.status_code}.")

    return parse_feed(response.content)


def parse_feed(raw: bytes) -> list[CollectedArticle]:
    parsed = feedparser.parse(raw)
    if not parsed.entries:
        if parsed.bozo:
            reason = getattr(parsed, "bozo_exception", None)
            raise CollectorError(f"Not a readable feed: {reason}")
        return []

    articles: list[CollectedArticle] = []
    for entry in parsed.entries:
        title = (entry.get("title") or "").strip()
        link = (entry.get("link") or "").strip()
        if not title or not link:
            continue
        content = None
        if entry.get("content"):
            content = entry["content"][0].get("value")
        articles.append(
            CollectedArticle(
                title=title,
                url=link,
                summary=entry.get("summary") or entry.get("description"),
                content=content,
                published_at=entry_time(entry),
            )
        )
    return articles


def entry_time(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    # feedparser normalises to a UTC struct_time; timegm reads it as UTC,
    # where time.mktime would read it as local time.
    return datetime.fromtimestamp(calendar.timegm(parsed), UTC)
