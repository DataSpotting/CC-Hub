"""Google Trends' daily trending searches, from its public RSS feed.

Replaces the spec's ``pytrends``, which scraped an internal endpoint and is
no longer maintained. Parsed with ElementTree rather than feedparser because
the traffic figure lives in Google's own namespace (``ht:approx_traffic``),
whose URI Google has changed before; ``{*}`` matches it whatever it is.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import httpx

from hub.curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedTrend,
    CollectorError,
)

FEED_URL = "https://trends.google.com/trending/rss"

_TRAFFIC = re.compile(r"([\d.,]+)\s*([KkMm]?)")


async def fetch_trends(client: httpx.AsyncClient, geo: str = "US") -> list[CollectedTrend]:
    try:
        response = await client.get(
            FEED_URL,
            params={"geo": geo},
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(
            f"Could not fetch Google Trends: {exc.__class__.__name__}: {exc}"
        ) from exc
    if response.status_code >= 400:
        raise CollectorError(f"Google Trends answered HTTP {response.status_code}.")
    return parse_trends(response.content)


def parse_trends(raw: bytes) -> list[CollectedTrend]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise CollectorError(f"Google Trends sent something that is not RSS: {exc}") from exc

    trends: list[CollectedTrend] = []
    for item in root.iter("item"):
        name = (item.findtext("title") or "").strip()
        if not name:
            continue
        trends.append(
            CollectedTrend(
                name=name,
                rank=len(trends) + 1,
                volume=parse_traffic(item.findtext("{*}approx_traffic")),
            )
        )
    return trends


def parse_traffic(raw: str | None) -> int | None:
    """``"10,000+"`` -> 10000, ``"2K+"`` -> 2000. None when there is no number."""
    if not raw:
        return None
    match = _TRAFFIC.search(raw)
    if not match:
        return None
    try:
        number = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    multiplier = {"k": 1_000, "m": 1_000_000}.get(match.group(2).lower(), 1)
    return int(number * multiplier)
