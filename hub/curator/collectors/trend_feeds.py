"""What is trending on each platform that publishes it, kept apart.

Google Trends has its own module (``google_trends``); the rest are here, one
function each, behind ``feeds_for``. None of them needs a key. They are
separate lists on purpose: a platform's list means something only next to
itself, and the operator wants news and politics, which only some of them can
say (Bluesky tags each trend with a category; Mastodon's *links* are news
articles; Google News's front page and its local sections are news by
definition).

The response shapes follow each platform's documentation (Mastodon, Bluesky's
lexicon) or its long-stable public feeds (Google News), but this was
written where none of them can be reached, so they have only run against
recorded fakes. Each one returns nothing it cannot read rather than guessing.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import feedparser
import httpx

from hub.curator.collectors import google_news, google_trends
from hub.curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedTrend,
    CollectorError,
)
from hub.curator.config import CuratorSettings

LIMIT = 25

#: What kind of trend a feed's own lists are, when the platform does not say.
GENERAL, NEWS, POLITICS, LOCAL = "general", "news", "politics", "local"
#: The two the "news & politics" view keeps.
NEWS_CATEGORIES = (NEWS, POLITICS)

BLUESKY_CATEGORIES = {
    "politics": POLITICS,
    "news": NEWS,
    "world": NEWS,
    "business": NEWS,
    "government": POLITICS,
}


@dataclass
class Feed:
    #: Stored as ``Trend.source``; one board per key.
    key: str
    label: str
    category: str
    fetch: Callable[[httpx.AsyncClient], Awaitable[list[CollectedTrend]]]


async def _get_json(client: httpx.AsyncClient, name: str, url: str, **params):
    try:
        response = await client.get(
            url,
            params=params or None,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not reach {name}: {exc.__class__.__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise CollectorError(f"{name} answered HTTP {response.status_code}.")
    try:
        return response.json()
    except ValueError as exc:
        raise CollectorError(f"{name} sent something that is not JSON.") from exc


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_url(value, *, base: str = "") -> str | None:
    """An http(s) address or None: these end up in an href."""
    text = (value or "").strip() if isinstance(value, str) else ""
    if text.startswith("/") and base:
        text = base + text
    parts = urlsplit(text)
    return text[:2048] if parts.scheme in ("http", "https") and parts.hostname else None


# --- Bluesky -----------------------------------------------------------------

BLUESKY = "https://public.api.bsky.app/xrpc"


async def bluesky(client: httpx.AsyncClient) -> list[CollectedTrend]:
    """Bluesky's trending topics, each with the category Bluesky gives it."""
    try:
        body = await _get_json(client, "Bluesky", f"{BLUESKY}/app.bsky.unspecced.getTrends", limit=LIMIT)
    except CollectorError:
        # Older servers only have the plain list of topics.
        body = await _get_json(
            client, "Bluesky", f"{BLUESKY}/app.bsky.unspecced.getTrendingTopics", limit=LIMIT
        )
    return parse_bluesky(body)


def parse_bluesky(body) -> list[CollectedTrend]:
    items = []
    if isinstance(body, dict):
        items = body.get("trends") or body.get("topics") or []
    trends: list[CollectedTrend] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = (item.get("displayName") or item.get("topic") or "").strip()
        if not name:
            continue
        category = BLUESKY_CATEGORIES.get(str(item.get("category") or "").lower(), GENERAL)
        trends.append(
            CollectedTrend(
                name=name[:500],
                rank=len(trends) + 1,
                volume=_int(item.get("postCount")),
                category=category,
                url=_safe_url(item.get("link"), base="https://bsky.app"),
            )
        )
    return trends[:LIMIT]


# --- Mastodon ----------------------------------------------------------------


def _uses(history) -> int | None:
    """Accounts that used it over the last two days Mastodon reports."""
    if not isinstance(history, list):
        return None
    total = [_int(day.get("accounts")) for day in history[:2] if isinstance(day, dict)]
    total = [n for n in total if n is not None]
    return sum(total) if total else None


def parse_mastodon_tags(body) -> list[CollectedTrend]:
    trends: list[CollectedTrend] = []
    for item in body if isinstance(body, list) else []:
        name = (item.get("name") or "").strip() if isinstance(item, dict) else ""
        if name:
            trends.append(
                CollectedTrend(
                    name=f"#{name}"[:500],
                    rank=len(trends) + 1,
                    volume=_uses(item.get("history")),
                    category=GENERAL,
                    url=_safe_url(item.get("url")),
                )
            )
    return trends[:LIMIT]


def parse_mastodon_links(body) -> list[CollectedTrend]:
    """The articles people on the server are sharing most: news, by nature."""
    trends: list[CollectedTrend] = []
    for item in body if isinstance(body, list) else []:
        if not isinstance(item, dict):
            continue
        title = re.sub(r"\s+", " ", item.get("title") or "").strip()
        url = _safe_url(item.get("url"))
        if title and url:
            trends.append(
                CollectedTrend(
                    name=title[:500],
                    rank=len(trends) + 1,
                    volume=_uses(item.get("history")),
                    category=NEWS,
                    url=url,
                    detail=((item.get("provider_name") or "").strip() or None),
                )
            )
    return trends[:LIMIT]


# --- Google News -------------------------------------------------------------

GOOGLE_NEWS_TOPICS = {"nation": "U.S.", "world": "World"}


async def google_news_headlines(client: httpx.AsyncClient, topic: str) -> list[CollectedTrend]:
    """The front page of a Google News section: what it ranks first, in order."""
    return await _google_news_section(client, f"topic/{topic.upper()}", NEWS)


def local_key(place: str) -> str:
    """``googlenews-local-<place>``: one board per place, named by it."""
    return "googlenews-local-" + "-".join(re.findall(r"[a-z0-9]+", place.lower()))


async def google_news_local(client: httpx.AsyncClient, place: str) -> list[CollectedTrend]:
    """Google News's local section for a place ("Austin"): its own Local tab,
    so city news never mixes into the national boards."""
    return await _google_news_section(client, f"geo/{quote(place, safe='')}", LOCAL)


async def _google_news_section(client: httpx.AsyncClient, path: str, category: str) -> list[CollectedTrend]:
    try:
        response = await client.get(
            f"https://news.google.com/rss/headlines/section/{path}",
            params={"hl": "en-US", "gl": "US", "ceid": "US:en"},
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not reach Google News: {exc.__class__.__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise CollectorError(f"Google News answered HTTP {response.status_code}.")
    return parse_headlines(response.content, category)


def parse_headlines(raw: bytes, category: str = NEWS) -> list[CollectedTrend]:
    parsed = feedparser.parse(raw)
    if parsed.bozo and not parsed.entries:
        raise CollectorError("Google News sent something that is not a feed.")
    trends: list[CollectedTrend] = []
    for item in google_news.parse_entries(parsed.entries):
        url = _safe_url(item.url)
        if url:
            trends.append(
                CollectedTrend(
                    name=item.title[:500],
                    rank=len(trends) + 1,
                    category=category,
                    url=url,
                    detail=item.publisher,
                )
            )
    return trends[:LIMIT]


# --- The registry ------------------------------------------------------------


def feeds_for(settings: CuratorSettings) -> list[Feed]:
    """The boards to fetch, in the order the settings name their platforms.

    A name it does not know is passed over: an env file written for an older
    version, naming a platform since retired, must not stop the trends run.
    """
    wanted = settings.trend_feeds
    feeds: list[Feed] = []
    for name in wanted:
        if name == "google":
            feeds.append(
                Feed(
                    "google",
                    "Google Trends · searches",
                    GENERAL,
                    lambda c: google_trends.fetch_trends(c, settings.google_trends_geo),
                )
            )
        elif name == "bluesky":
            feeds.append(Feed("bluesky", "Bluesky · trending topics", GENERAL, bluesky))
        elif name == "mastodon":
            host = settings.mastodon_instance.strip().lower() or "mastodon.social"
            feeds.append(
                Feed(
                    "mastodon-links",
                    f"Mastodon ({host}) · news being shared",
                    NEWS,
                    lambda c, host=host: _mastodon(c, host, "links", parse_mastodon_links),
                )
            )
            feeds.append(
                Feed(
                    "mastodon-tags",
                    f"Mastodon ({host}) · hashtags",
                    GENERAL,
                    lambda c, host=host: _mastodon(c, host, "tags", parse_mastodon_tags),
                )
            )
        elif name == "googlenews":
            for topic, label in GOOGLE_NEWS_TOPICS.items():
                feeds.append(
                    Feed(
                        f"googlenews-{topic}",
                        f"Google News · top {label} stories",
                        NEWS,
                        lambda c, topic=topic: google_news_headlines(c, topic),
                    )
                )
            for place in settings.local_places:
                feeds.append(
                    Feed(
                        local_key(place),
                        f"Google News · {place} local news",
                        LOCAL,
                        lambda c, place=place: google_news_local(c, place),
                    )
                )
    return feeds


async def _mastodon(client, host: str, kind: str, parse) -> list[CollectedTrend]:
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        raise CollectorError(f"MASTODON_INSTANCE {host!r} is not a host name.")
    body = await _get_json(client, f"Mastodon ({host})", f"https://{host}/api/v1/trends/{kind}", limit=LIMIT)
    return parse(body)


#: Labels for boards already stored, when the feed is no longer configured.
def label_for(key: str) -> str:
    fixed = {
        "google": "Google Trends · searches",
        "bluesky": "Bluesky · trending topics",
        "mastodon-links": "Mastodon · news being shared",
        "mastodon-tags": "Mastodon · hashtags",
        "googlenews-nation": "Google News · top U.S. stories",
        "googlenews-world": "Google News · top World stories",
    }
    if key in fixed:
        return fixed[key]
    if key.startswith("googlenews-local-"):
        return f"Google News · {key[17:].replace('-', ' ').title()} local news"
    return key
