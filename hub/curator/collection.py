"""One collection run: every active source, then the trends.

A source that fails records why on its own row and the run moves on. One
dead feed must not cost the other nine their articles, and the Sources page
is where the operator finds out which one it was.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from curator.collectors import gdelt, google_news, google_trends, newsapi, rss
from curator.collectors.base import CollectedArticle, CollectorError
from curator.config import CuratorSettings
from curator.ingest import IngestResult, store_articles
from curator.models import AppState, Source, Trend
from curator.timeutils import utcnow

logger = logging.getLogger(__name__)

NEWSAPI_USAGE_KEY = "newsapi_usage"
TRENDS_STATUS_KEY = "trends_status"

#: How far back NewsAPI is asked to search when a query has never run.
NEWSAPI_FIRST_LOOKBACK = timedelta(days=2)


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
    """A topic's search: Google News, then GDELT, then NewsAPI if it has a key.

    The operator's order: Google is free, current and names each outlet; the
    others stand in when it fails. A run that needed a backup says so on the
    source, so a Google that keeps failing is noticed.
    """
    query = (source.config or {})["query"]
    failures: list[str] = []
    attempts = [("Google News", lambda: google_news.search(client, query)),
                ("GDELT", lambda: gdelt.search(client, query))]
    if settings.newsapi_key:
        attempts.append(("NewsAPI", lambda: _newsapi(session, client, settings, source, now, query, dry_run=dry_run)))
    for name, attempt in attempts:
        try:
            articles = await attempt()
        except CollectorError as exc:
            failures.append(f"{name}: {exc}")
            continue
        note = "; ".join(failures) + f". Used {name} instead." if failures else None
        return articles, note
    raise CollectorError(" | ".join(failures))


async def _newsapi(session, client, settings, source, now, query, *, dry_run):
    if await newsapi_requests_today(session, now) >= settings.newsapi_daily_budget:
        raise CollectorError(f"Today's NewsAPI budget of {settings.newsapi_daily_budget} requests is used up.")
    since = source.last_checked or (now - NEWSAPI_FIRST_LOOKBACK)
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

    sources = (
        await session.scalars(
            select(Source)
            .where(Source.is_active.is_(True), Source.source_type.in_(("rss", "search", "newsapi")))
            .order_by(Source.id)
        )
    ).all()

    for source in sources:
        if not source.is_fetchable:
            continue
        entry = SourceReport(name=source.name)
        report.sources.append(entry)
        try:
            items, note = await _fetch(session, client, settings, source, now, dry_run=dry_run)
        except CollectorError as exc:
            entry.error = str(exc)
            logger.warning("Source %r failed: %s", source.name, exc)
            if not dry_run:
                source.last_error = entry.error[:2000]
                source.last_checked = now
                await session.commit()
            continue

        entry.fetched = len(items)
        if dry_run:
            continue

        entry.result = await store_articles(session, source, items, now=now)
        # A search that had to fall back still worked, but says how.
        source.last_error = note[:2000] if note else None
        source.last_checked = now
        await session.commit()
        logger.info(
            "Source %r: %d new, %d duplicates, %d already stored or unusable",
            source.name,
            entry.result.stored,
            entry.result.duplicates,
            entry.result.skipped,
        )

    return report


# --- Trends ------------------------------------------------------------------


async def collect_trends(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> tuple[int, str | None]:
    """Store the current trending searches. Returns (count, error)."""
    now = now or utcnow()
    try:
        trends = await google_trends.fetch_trends(client, settings.google_trends_geo)
    except CollectorError as exc:
        logger.warning("Google Trends failed: %s", exc)
        if not dry_run:
            await set_state(
                session, TRENDS_STATUS_KEY, {"error": str(exc), "at": now.isoformat()}
            )
            await session.commit()
        return 0, str(exc)

    if dry_run:
        return len(trends), None

    for trend in trends:
        session.add(
            Trend(
                source="google",
                name=trend.name[:500],
                rank=trend.rank,
                volume=trend.volume,
                detected_at=now,
            )
        )
    await set_state(session, TRENDS_STATUS_KEY, {"error": None, "at": now.isoformat()})
    await session.commit()
    return len(trends), None


async def prune_trends(session: AsyncSession, older_than: datetime) -> int:
    result = await session.execute(delete(Trend).where(Trend.detected_at < older_than))
    return result.rowcount or 0
