"""GDELT's DOC 2.0 article search: the first backup when Google News fails.

Free for any use, no key, updated every 15 minutes, worldwide. Each result
gives the article's own address and its site's domain, which stands in for
the publisher's name. Its query language is close to Google's with one
difference handled here: terms joined by OR must sit inside parentheses.
GDELT also refuses terms of fewer than three letters ("AI").
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import httpx

from hub.curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedArticle,
    CollectorError,
)

ENDPOINT = "https://api.gdeltproject.org/api/v2/doc/doc"
MAX_RECORDS = 75
TIMESPAN = "1d"

_TOKEN = re.compile(r'"[^"]*"|\(|\)|\S+')


def _top_level(query: str) -> list[str]:
    """Terms at the top level; a parenthesised group stays one term."""
    terms: list[str] = []
    depth = 0
    for token in _TOKEN.findall(query):
        if depth:
            terms[-1] += ("" if token == ")" or terms[-1].endswith("(") else " ") + token
        else:
            terms.append(token)
        depth += (token == "(") - (token == ")")
    return terms


def gdelt_query(query: str) -> str:
    """Wrap each top-level run of ``a OR b OR c`` in parentheses, as GDELT
    requires; everything else passes through unchanged."""
    terms = _top_level(query)
    out: list[str] = []
    i = 0
    while i < len(terms):
        run = [terms[i]]
        while i + 2 < len(terms) and terms[i + 1] == "OR":
            run += ["OR", terms[i + 2]]
            i += 2
        out.append(f"({' '.join(run)})" if len(run) > 1 else run[0])
        i += 1
    return " ".join(out)


async def search(
    client: httpx.AsyncClient, query: str, timespan: str = TIMESPAN
) -> list[CollectedArticle]:
    params = {
        "query": f"{gdelt_query(query)} sourcelang:english",
        "mode": "ArtList",
        "format": "json",
        "maxrecords": MAX_RECORDS,
        "timespan": timespan,
        "sort": "DateDesc",
    }
    try:
        response = await client.get(
            ENDPOINT, params=params, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not reach GDELT: {exc.__class__.__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise CollectorError(f"GDELT answered HTTP {response.status_code}.")
    try:
        body = response.json()
    except ValueError as exc:
        # GDELT explains a bad query in plain text rather than JSON.
        raise CollectorError(f"GDELT refused the search: {response.text[:200]}") from exc
    return parse_articles(body.get("articles") or [])


def parse_articles(items: list[dict]) -> list[CollectedArticle]:
    articles = []
    for item in items:
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        if not title or not url:
            continue
        articles.append(
            CollectedArticle(
                title=title,
                url=url,
                published_at=_seen(item.get("seendate")),
                publisher=(item.get("domain") or "").strip() or None,
            )
        )
    return articles


def _seen(raw: str | None) -> datetime | None:
    try:
        return datetime.strptime(raw or "", "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
