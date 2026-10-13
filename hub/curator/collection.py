"""One collection run: every active source, then the trends.

A source that fails records why on its own row and the run moves on. One
dead feed must not cost the other nine their articles, and the Sources page
is where the operator finds out which one it was.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from curator import subreddits
from curator.collectors import gdelt, google_news, newsapi, rss, trend_feeds
from curator.collectors.base import CollectedArticle, CollectorError
from curator.config import CuratorSettings
from curator.ingest import IngestResult, store_articles
from curator.models import AppState, Source, Trend, TrendCluster
from curator.timeutils import utcnow

logger = logging.getLogger(__name__)

NEWSAPI_USAGE_KEY = "newsapi_usage"
TRENDS_STATUS_KEY = "trends_status"
CROSS_STATUS_KEY = "cross_status"

#: How far back NewsAPI is asked to search when a query has never run.
NEWSAPI_FIRST_LOOKBACK = timedelta(days=2)
#: The widest window a search source asks for after a long gap (Google's
#: ``when:7d``). Past that, stories are too old to post anyway.
MAX_SEARCH_DAYS = 7


def search_days(since: datetime, now: datetime) -> int:
    """Whole days back to search so nothing since ``since`` is missed, 1-7.

    Collection runs every few hours and asks for the last day; after the PC was
    off for a weekend, a one-day window would never see Saturday's stories.
    """
    days = math.ceil((now - since).total_seconds() / 86_400)
    return min(max(days, 1), MAX_SEARCH_DAYS)


@dataclass
class SourceReport:
    name: str
    fetched: int = 0
    result: IngestResult = field(default_factory=IngestResult)
    error: str | None = None


@dataclass
class CollectionReport:
    sources: list[SourceReport] = field(default_factory=list)

    @property
    def totals(self) -> IngestResult:
        total = IngestResult()
        for report in self.sources:
            total += report.result
        return total

    @property
    def failed(self) -> list[SourceReport]:
        return [report for report in self.sources if report.error]


# --- App state ---------------------------------------------------------------


async def get_state(session: AsyncSession, key: str) -> dict:
    row = await session.get(AppState, key)
    return dict(row.value or {}) if row is not None else {}


async def set_state(session: AsyncSession, key: str, value: dict) -> None:
    row = await session.get(AppState, key)
    if row is None:
        session.add(AppState(key=key, value=value, updated_at=utcnow()))
    else:
        row.value = value
        row.updated_at = utcnow()


async def newsapi_requests_today(session: AsyncSession, now: datetime) -> int:
    usage = await get_state(session, NEWSAPI_USAGE_KEY)
    # NewsAPI's day is UTC; so is ``now``.
    return int(usage.get("count", 0)) if usage.get("date") == now.date().isoformat() else 0


async def _count_newsapi_request(session: AsyncSession, now: datetime) -> None:
    used = await newsapi_requests_today(session, now)
    await set_state(
        session, NEWSAPI_USAGE_KEY, {"date": now.date().isoformat(), "count": used + 1}
    )


# --- Articles ----------------------------------------------------------------


async def _fetch(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    source: Source,
    now: datetime,
    *,
    dry_run: bool,
) -> tuple[list[CollectedArticle], str | None]:
    """The source's articles, and a note when a search needed a backup."""
    config = source.config or {}
    if source.source_type == "rss":
        return await rss.fetch_feed(client, config["url"]), None

    if source.source_type == "search":
        return await _search(session, client, settings, source, now, dry_run=dry_run)

    if source.source_type == "newsapi":
        if not settings.newsapi_key:
            raise CollectorError("NEWSAPI_KEY is not set in curator/.env.")
        if await newsapi_requests_today(session, now) >= settings.newsapi_daily_budget:
            raise CollectorError(
                f"Today's NewsAPI budget of {settings.newsapi_daily_budget} requests "
                "is used up; this query runs again tomorrow (UTC)."
            )
        since = source.last_checked or (now - NEWSAPI_FIRST_LOOKBACK)
        if not dry_run:
            # Counted before the call: a request that errors still used quota.
            await _count_newsapi_request(session, now)
            await session.commit()
        return await newsapi.search(client, settings.newsapi_key, config["query"], since=since), None

    raise CollectorError(f"Nothing to fetch for a {source.source_type!r} source.")


async def _search(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    source: Source,
    now: datetime,
    *,
    dry_run: bool,
) -> tuple[list[CollectedArticle], str | None]:
    """A topic's search, as the operator's order of backups runs it, over the
    time since it last ran."""
    since = source.last_checked or (now - NEWSAPI_FIRST_LOOKBACK)
    return await search_web(
        session, client, settings, (source.config or {})["query"],
        since=since, now=now, days=search_days(since, now), dry_run=dry_run,
    )


async def search_web(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    query: str,
    *,
    since: datetime,
    now: datetime,
    days: int = 1,
    dry_run: bool = False,
) -> tuple[list[CollectedArticle], str | None]:
    """Google News, then GDELT, then NewsAPI if it has a key.

    The operator's order: Google is free, current and names each outlet; the
    others stand in when it fails. A run that needed a backup says so, so a
    Google that keeps failing is noticed. The Sources page's searches and the
    Search page both come through here.
    """
    failures: list[str] = []
    attempts = [("Google News", lambda: google_news.search(client, query, f"when:{days}d")),
                ("GDELT", lambda: gdelt.search(client, query, f"{days}d"))]
    if settings.newsapi_key:
        attempts.append(("NewsAPI", lambda: _newsapi(session, client, settings, since, now, query, dry_run=dry_run)))
    for name, attempt in attempts:
        try:
            articles = await attempt()
        except CollectorError as exc:
            failures.append(f"{name}: {exc}")
            continue
        note = "; ".join(failures) + f". Used {name} instead." if failures else None
        return articles, note
    raise CollectorError(" | ".join(failures))


async def _newsapi(session, client, settings, since, now, query, *, dry_run):
    if await newsapi_requests_today(session, now) >= settings.newsapi_daily_budget:
        raise CollectorError(f"Today's NewsAPI budget of {settings.newsapi_daily_budget} requests is used up.")
    if not dry_run:
        await _count_newsapi_request(session, now)
        await session.commit()
    return await newsapi.search(client, settings.newsapi_key, query, since=since)


async def collect_articles(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> CollectionReport:
    """Fetch every active source. With ``dry_run`` nothing is written at all."""
    now = now or utcnow()
    report = CollectionReport()

    # Ids, not rows: a rollback after a failed source expires every loaded
    # row, and reading an expired one outside the database call cannot load it.
    source_ids = (
        await session.scalars(
            select(Source.id)
            .where(Source.is_active.is_(True), Source.source_type.in_(("rss", "search", "newsapi")))
            .order_by(Source.id)
        )
    ).all()

    for source_id in source_ids:
        source = await session.get(Source, source_id)
        if source is None or not source.is_fetchable:
            continue
        entry = SourceReport(name=source.name)
        report.sources.append(entry)
        try:
            items, note = await _fetch(session, client, settings, source, now, dry_run=dry_run)
            entry.fetched = len(items)
            if dry_run:
                continue
            entry.result = await store_articles(session, source, items, now=now)
        except Exception as exc:
            # A CollectorError is the expected kind; anything else (a source
            # with a broken config, a database hiccup storing one feed) is
            # still that source's failure, not the run's.
            expected = isinstance(exc, CollectorError)
            entry.error = str(exc) if expected else f"{exc.__class__.__name__}: {exc}"
            entry.result = IngestResult()
            if expected:
                logger.warning("Source %r failed: %s", entry.name, exc)
            else:
                logger.exception("Source %r failed", entry.name)
            if not dry_run:
                await session.rollback()
                source = await session.get(Source, source_id)
                if source is not None:
                    source.last_error = entry.error[:2000]
                    source.last_checked = now
                    await session.commit()
            continue

        # A search that had to fall back still worked, but says how.
        source.last_error = note[:2000] if note else None
        source.last_checked = now
        await session.commit()
        logger.info(
            "Source %r: %d new, %d duplicates, %d already stored or unusable",
            entry.name,
            entry.result.stored,
            entry.result.duplicates,
            entry.result.skipped,
        )

    return report


# --- Trends ------------------------------------------------------------------


def _failure_lines(feeds, failures) -> list[str]:
    """One line per failure; a platform whose every feed failed (Reddit refusing
    us) gets one line, not one per subreddit."""
    lines: list[str] = []
    said: set[str] = set()
    for feed, message in failures:
        if feed.group and all(any(f is g for f, _ in failures) for g in feeds if g.group == feed.group):
            if feed.group not in said:
                said.add(feed.group)
                lines.append(f"{feed.group}: {message}")
            continue
        lines.append(f"{feed.label}: {message}")
    return lines


async def collect_trends(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> tuple[int, str | None]:
    """Store what is trending on each configured platform, one board apiece.

    Returns (count, error). A platform that fails is recorded under its own
    name and the others still run; ``error`` is every failure, or None.
    """
    now = now or utcnow()
    total = 0
    failures: list[tuple[trend_feeds.Feed, str]] = []
    per_feed: dict[str, dict] = {}
    # Subreddits are the operator's list in the database (seeded from the env).
    listed = await subreddits.active(session, settings, seed=not dry_run)
    feeds = trend_feeds.feeds_for(settings, listed)
    for feed in feeds:
        try:
            trends = await feed.fetch(client)
        except CollectorError as exc:
            logger.warning("%s failed: %s", feed.label, exc)
            failures.append((feed, str(exc)))
            per_feed[feed.key] = {"count": 0, "error": str(exc)}
            continue
        per_feed[feed.key] = {"count": len(trends), "error": None}
        total += len(trends)
        if dry_run:
            continue
        for trend in trends:
            session.add(
                Trend(
                    source=feed.key,
                    name=trend.name[:500],
                    rank=trend.rank,
                    volume=trend.volume,
                    detected_at=now,
                    category=feed.category if feed.category_is_set else (trend.category or feed.category),
                    url=trend.url,
                    detail=(trend.detail or "")[:255] or None,
                )
            )

    error = " | ".join(_failure_lines(feeds, failures)) or None
    if not dry_run:
        await set_state(
            session,
            TRENDS_STATUS_KEY,
            {"error": error, "at": now.isoformat(), "feeds": per_feed},
        )
        await session.commit()
    return total, error


async def prune_trends(session: AsyncSession, older_than: datetime) -> int:
    await session.execute(delete(TrendCluster).where(TrendCluster.detected_at < older_than))
    result = await session.execute(delete(Trend).where(Trend.detected_at < older_than))
    return result.rowcount or 0
