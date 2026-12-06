"""Storing collected articles: normalising, de-duplicating, truncating.

Everything a collector hands over passes through ``store_articles``, so the
rules about what an article is live in one place whichever source it came
from.
"""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.collectors.base import CollectedArticle
from hub.curator.models import Article, Source
from hub.curator.ratings.link import link_source
from hub.curator.sources import deleted_names
from hub.curator.timeutils import to_naive_utc, utcnow

#: How far back a same-titled article counts as the same story. Longer, and
#: a recurring headline ("Fed holds rates steady") would swallow next month's.
DUPLICATE_WINDOW = timedelta(hours=72)

MAX_TITLE = 500
MAX_URL = 2048
MAX_SUMMARY = 5_000
MAX_CONTENT = 20_000

#: Query parameters that identify a click, not a page.
_TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "ocid", "cmpid"}

#: Credibility given to a publisher first seen through a search: "unknown",
#: until the operator says otherwise on the Sources page.
DEFAULT_PUBLISHER_CREDIBILITY = 0.5


@dataclass
class IngestResult:
    stored: int = 0
    duplicates: int = 0
    skipped: int = 0

    def __iadd__(self, other: IngestResult) -> IngestResult:
        self.stored += other.stored
        self.duplicates += other.duplicates
        self.skipped += other.skipped
        return self


def normalise_url(raw: str | None) -> str | None:
    """The canonical form of an article URL, or None if it is not a web page.

    Anything but http(s) is refused outright: the URL ends up in an ``href``
    on the rating page, and Jinja's escaping does nothing about a
    ``javascript:`` scheme.
    """
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None

    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    netloc = parts.netloc.lower()
    url = urlunsplit((scheme, netloc, parts.path or "/", urlencode(query), ""))
    return url if len(url) <= MAX_URL else None


def url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def title_hash(title: str, publisher: str | None = None) -> str:
    """A hash that two copies of the same headline share.

    Case, punctuation and accents are dropped, and so is a trailing
    " - Publisher" -- NewsAPI appends the outlet's name to most titles, and
    the same story from the outlet's own feed does not have it.
    """
    text = title.lower()
    if publisher:
        # Before the ASCII fold below, which would drop the dash it matches.
        suffix = re.escape(publisher.lower())
        text = re.sub(rf"\s*[-|\u2013\u2014]\s*{suffix}\s*$", "", text)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def plain_text(raw: str | None, limit: int) -> str | None:
    """Feed summaries are HTML. Store text: it goes to the model and the page."""
    if not raw:
        return None
    extractor = _TextExtractor()
    try:
        extractor.feed(raw)
        extractor.close()
        text = "".join(extractor.parts)
    except Exception:  # HTMLParser is lenient, but a feed can be anything
        text = html.unescape(raw)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or None


async def publisher_source(session: AsyncSession, name: str) -> Source:
    """The Source row a publisher's articles are credited to, created if new."""
    name = name.strip()[:255]
    existing = await session.scalar(select(Source).where(Source.name == name))
    if existing is not None:
        return existing
    # An outlet a feed already covers ("The New York Times", credited by the
    # NYT section feeds) keeps the credibility the operator gave it there.
    known = await session.scalar(
        select(func.max(Source.credibility)).where(func.lower(Source.attribution) == name.lower())
    )
    source = Source(
        name=name,
        source_type="publisher",
        credibility=known if known is not None else DEFAULT_PUBLISHER_CREDIBILITY,
        is_active=True,
    )
    session.add(source)
    await session.flush()
    # Rated or not is known now, so the article list can filter on it at once.
    await link_source(session, source)
    return source


async def store_articles(
    session: AsyncSession,
    source: Source,
    items: list[CollectedArticle],
    *,
    now: datetime | None = None,
) -> IngestResult:
    """Add new articles; skip ones already stored; link same-story duplicates.

    Does not commit -- the caller commits once per source, so a failure part
    way through one feed does not lose the ones before it.
    """
    now = now or utcnow()
    result = IngestResult()
    seen_urls: set[str] = set()
    deleted = await deleted_names(session) if any(item.publisher for item in items) else set()

    for item in items:
        url = normalise_url(item.url)
        title = re.sub(r"\s+", " ", html.unescape(item.title or "")).strip()[:MAX_TITLE]
        if url is None or not title:
            result.skipped += 1
            continue

        digest = url_hash(url)
        if digest in seen_urls:
            result.skipped += 1
            continue
        seen_urls.add(digest)
        if await session.scalar(select(Article.id).where(Article.url_hash == digest)):
            result.skipped += 1
            continue

        credited = source
        if item.publisher and item.publisher != source.name:
            publisher = item.publisher.strip()[:255]
            if publisher in deleted and not await session.scalar(
                select(Source.id).where(Source.name == publisher)
            ):
                # Deleted on purpose: making it again would undo that.
                result.skipped += 1
                continue
            credited = await publisher_source(session, item.publisher)

        t_hash = title_hash(title, credited.name)
        original_id = await session.scalar(
            select(Article.id)
            .where(
                Article.title_hash == t_hash,
                Article.duplicate_of_id.is_(None),
                Article.fetched_at >= now - DUPLICATE_WINDOW,
            )
            .order_by(Article.fetched_at)
            .limit(1)
        )

        article = Article(
            title=title,
            url=url,
            url_hash=digest,
            title_hash=t_hash,
            source_id=credited.id,
            summary=plain_text(item.summary, MAX_SUMMARY),
            content=plain_text(item.content, MAX_CONTENT),
            published_at=to_naive_utc(item.published_at),
            fetched_at=now,
            duplicate_of_id=original_id,
        )
        session.add(article)
        # Flushed per row so the next item's duplicate check can see it.
        await session.flush()

        if original_id is not None:
            result.duplicates += 1
        else:
            result.stored += 1

    return result
