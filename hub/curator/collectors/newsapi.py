"""NewsAPI's /v2/everything search.

The free Developer plan allows 100 requests a day, returns articles with a
24-hour delay, and truncates ``content`` to about 200 characters -- so this is
one source among several, not the backbone. The key goes in a header rather
than the query string so it never appears in a logged URL.
"""

from __future__ import annotations

import re
from datetime import datetime

import httpx

from hub.curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedArticle,
    CollectorError,
)

ENDPOINT = "https://newsapi.org/v2/everything"
PAGE_SIZE = 100

#: NewsAPI appends "... [+1234 chars]" to the truncated content.
_TRUNCATION_MARK = re.compile(r"\s*(?:…|\.\.\.)?\s*\[\+\d+ chars\]\s*$")


async def search(
    client: httpx.AsyncClient, api_key: str, query: str, *, since: datetime | None
) -> list[CollectedArticle]:
    params = {
        "q": query,
        "language": "en",
        "sortBy": "publishedAt",
        "pageSize": PAGE_SIZE,
    }
    if since is not None:
        params["from"] = since.replace(microsecond=0).isoformat()

    try:
        response = await client.get(
            ENDPOINT,
            params=params,
            headers={"X-Api-Key": api_key, "User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not reach NewsAPI: {exc.__class__.__name__}: {exc}") from exc

    try:
        body = response.json()
    except ValueError as exc:
        raise CollectorError(f"NewsAPI answered HTTP {response.status_code} with no JSON.") from exc

    if response.status_code >= 400 or body.get("status") != "ok":
        # NewsAPI names the problem: apiKeyInvalid, rateLimited, parameterInvalid...
        code = body.get("code") or f"HTTP {response.status_code}"
        message = body.get("message") or "no message"
        raise CollectorError(f"NewsAPI refused the request ({code}): {message}")

    return parse_articles(body.get("articles") or [])


def parse_articles(items: list[dict]) -> list[CollectedArticle]:
    articles: list[CollectedArticle] = []
    for item in items:
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        # Deleted articles stay in the index as "[Removed]" placeholders.
        if not title or not url or title == "[Removed]":
            continue
        content = item.get("content")
        if content:
            content = _TRUNCATION_MARK.sub("", content)
        articles.append(
            CollectedArticle(
                title=title,
                url=url,
                summary=item.get("description"),
                content=content,
                published_at=_parse_time(item.get("publishedAt")),
                publisher=((item.get("source") or {}).get("name") or "").strip() or None,
            )
        )
    return articles


def _parse_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
