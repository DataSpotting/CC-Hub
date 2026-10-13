"""What is trending on each platform that publishes it, kept apart.

Google Trends has its own module (``google_trends``); the rest are here, one
function each, behind ``feeds_for``. None of them needs a key. They are
separate lists on purpose: a platform's list means something only next to
itself, and the operator wants news and politics, which only some of them can
say (Bluesky tags each trend with a category; Mastodon's *links* are news
articles; Reddit's news subreddits and Google News's front page are news by
definition).

The response shapes follow each platform's documentation (Mastodon, Bluesky's
lexicon) or its long-stable public JSON (Reddit, Google News), but this was
written where none of them can be reached, so they have only run against
recorded fakes. Each one returns nothing it cannot read rather than guessing.
"""

from __future__ import annotations

import re
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

import feedparser
import httpx

from curator.collectors import google_news, google_trends
from curator.collectors.base import (
    TIMEOUT_SECONDS,
    USER_AGENT,
    CollectedTrend,
    CollectorError,
)
from curator.config import CuratorSettings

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
    #: Feeds from one platform that fail for one reason (Reddit refusing us)
    #: are reported once, not once each.
    group: str | None = None
    #: The operator chose this feed's category (a subreddit's type), so it beats
    #: whatever a parser guessed.
    category_is_set: bool = False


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


# --- Reddit ------------------------------------------------------------------

#: Subreddits that are politics rather than general news.
POLITICS_SUBREDDITS = {"politics", "uspolitics", "political_revolution", "conservative", "liberal"}


def parse_reddit(body, subreddit: str) -> list[CollectedTrend]:
    category = POLITICS if subreddit.lower() in POLITICS_SUBREDDITS else NEWS
    children = ((body or {}).get("data") or {}).get("children") if isinstance(body, dict) else None
    trends: list[CollectedTrend] = []
    for child in children or []:
        post = child.get("data") if isinstance(child, dict) else None
        if not isinstance(post, dict) or post.get("stickied") or post.get("over_18"):
            continue
        title = re.sub(r"\s+", " ", post.get("title") or "").strip()
        if not title:
            continue
        trends.append(
            CollectedTrend(
                name=title[:500],
                rank=len(trends) + 1,
                volume=_int(post.get("score")),
                category=category,
                url=_safe_url(post.get("permalink"), base="https://www.reddit.com"),
                detail=f"r/{subreddit}",
            )
        )
    return trends[:LIMIT]


# --- Google News -------------------------------------------------------------

GOOGLE_NEWS_TOPICS = {"nation": "U.S.", "world": "World"}


async def google_news_headlines(client: httpx.AsyncClient, topic: str) -> list[CollectedTrend]:
    """The front page of a Google News section: what it ranks first, in order."""
    try:
        response = await client.get(
            f"https://news.google.com/rss/headlines/section/topic/{topic.upper()}",
            params={"hl": "en-US", "gl": "US", "ceid": "US:en"},
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise CollectorError(f"Could not reach Google News: {exc.__class__.__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise CollectorError(f"Google News answered HTTP {response.status_code}.")
    return parse_headlines(response.content)


def parse_headlines(raw: bytes) -> list[CollectedTrend]:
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
                    category=NEWS,
                    url=url,
                    detail=item.publisher,
                )
            )
    return trends[:LIMIT]


# --- The registry ------------------------------------------------------------


def feeds_for(
    settings: CuratorSettings, subreddits: list[tuple[str, str]] | None = None
) -> list[Feed]:
    """The boards to fetch, in the order the settings name their platforms.

    ``subreddits`` is ``(name, category)`` as the Trending page keeps them; left
    out, the ``REDDIT_SUBREDDITS`` list is used.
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
        elif name == "reddit":
            listed = subreddits if subreddits is not None else [
                (sub, POLITICS if sub in POLITICS_SUBREDDITS else NEWS) for sub in settings.subreddits
            ]
            for sub, category in listed:
                feeds.append(
                    Feed(
                        f"reddit-{sub}",
                        f"Reddit · r/{sub}",
                        category,
                        lambda c, sub=sub: fetch_subreddit(c, sub, settings),
                        group="Reddit",
                        category_is_set=True,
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
    return feeds


async def _mastodon(client, host: str, kind: str, parse) -> list[CollectedTrend]:
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        raise CollectorError(f"MASTODON_INSTANCE {host!r} is not a host name.")
    body = await _get_json(client, f"Mastodon ({host})", f"https://{host}/api/v1/trends/{kind}", limit=LIMIT)
    return parse(body)


def reddit_user_agent(settings: CuratorSettings) -> str:
    """Reddit's own format; a generic or script-like agent is refused outright."""
    who = re.sub(r"[^A-Za-z0-9_-]", "", re.sub(r"^/?u/", "", settings.reddit_user_agent_name.strip()))
    return f"python:news-curator:0.1 (by /u/{who})" if who else "python:news-curator:0.1 (personal news reader)"


def parse_reddit_rss(raw: bytes, subreddit: str) -> list[CollectedTrend]:
    """Reddit's RSS for a subreddit: titles and links, no scores."""
    category = POLITICS if subreddit.lower() in POLITICS_SUBREDDITS else NEWS
    trends: list[CollectedTrend] = []
    for entry in feedparser.parse(raw).entries:
        title = re.sub(r"\s+", " ", entry.get("title") or "").strip()
        if title:
            trends.append(
                CollectedTrend(
                    name=title[:500], rank=len(trends) + 1, category=category,
                    url=_safe_url(entry.get("link")), detail=f"r/{subreddit}",
                )
            )
    return trends[:LIMIT]


async def _reddit_get(client, url, user_agent, *, params=None, headers=None):
    response = await client.get(
        url, params=params, timeout=TIMEOUT_SECONDS, follow_redirects=True,
        headers={"User-Agent": user_agent, **(headers or {})},
    )
    if response.status_code >= 400:
        raise CollectorError(f"HTTP {response.status_code}")
    return response


#: One app token per HTTP client, so a run over ten subreddits asks Reddit for
#: a token once rather than ten times. Weak, so a closed client takes it along.
_TOKENS: weakref.WeakKeyDictionary[httpx.AsyncClient, str] = weakref.WeakKeyDictionary()


async def _reddit_token(client, settings, user_agent) -> str:
    try:
        return _TOKENS[client]
    except (KeyError, TypeError):
        pass
    response = await client.post(
        "https://www.reddit.com/api/v1/access_token",
        data={"grant_type": "client_credentials"},
        auth=(settings.reddit_client_id, settings.reddit_client_secret),
        headers={"User-Agent": user_agent}, timeout=TIMEOUT_SECONDS,
    )
    if response.status_code >= 400:
        raise CollectorError(f"HTTP {response.status_code}")
    token = response.json().get("access_token")
    if not token:
        raise CollectorError("no token in the answer")
    try:
        _TOKENS[client] = token
    except TypeError:
        pass
    return token


async def fetch_subreddit(client, sub: str, settings: CuratorSettings) -> list[CollectedTrend]:
    """A subreddit's hot posts, anonymously unless an app is configured.

    Tried in order: the app's token (only if one is set), the old site's JSON,
    then the RSS feed. What each answered is in the error, so a block is
    plain. The message names no subreddit: it is the same for all of them and is
    reported once.
    """
    agent = reddit_user_agent(settings)
    failures: list[str] = []
    attempts = []
    if settings.reddit_client_id and settings.reddit_client_secret:
        async def oauth():
            token = await _reddit_token(client, settings, agent)
            response = await _reddit_get(
                client, f"https://oauth.reddit.com/r/{sub}/hot", agent,
                params={"limit": 40, "raw_json": 1}, headers={"Authorization": f"bearer {token}"},
            )
            return parse_reddit(response.json(), sub)
        attempts.append(("app token", oauth))

    async def old_json():
        response = await _reddit_get(
            client, f"https://old.reddit.com/r/{sub}/hot.json", agent,
            params={"limit": 40, "raw_json": 1}, headers={"Accept": "application/json"},
        )
        return parse_reddit(response.json(), sub)

    async def rss():
        response = await _reddit_get(client, f"https://www.reddit.com/r/{sub}/hot/.rss", agent)
        return parse_reddit_rss(response.content, sub)

    attempts += [("json", old_json), ("rss", rss)]
    for name, attempt in attempts:
        try:
            trends = await attempt()
        except (CollectorError, httpx.HTTPError, ValueError) as exc:
            failures.append(f"{name} {exc if isinstance(exc, CollectorError) else exc.__class__.__name__}")
            continue
        if trends:
            return trends
        failures.append(f"{name} empty")
    asked = "requests" if settings.reddit_client_id and settings.reddit_client_secret else "anonymous requests"
    raise CollectorError(
        f"Reddit is refusing {asked} ({', '.join(failures)}). "
        "Remove reddit from TREND_SOURCES to hide this."
    )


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
    if key.startswith("reddit-"):
        return f"Reddit · r/{key[7:]}"
    return key
