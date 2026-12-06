"""What has been posted, per quote, from ``published_posts``.

Not from ``quotes.last_posted`` / ``times_posted``: those are the rotation's
cooldown state, and the Reset cooldown button clears ``last_posted`` -- a
"posted" filter built on them would silently forget a quote the moment it was
reset. The history table is append-only, so it cannot.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import ColumnElement, Subquery, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.models import PublishedPost


@dataclass(frozen=True)
class HistoryWindow:
    """Narrows which published posts count: one platform, and/or a time range."""

    platform: str = ""
    since: datetime | None = None
    until: datetime | None = None  # exclusive


@dataclass
class QuoteHistory:
    times: int = 0
    last: datetime | None = None
    #: platform -> how many of this quote's posts went there
    platforms: dict[str, int] = field(default_factory=dict)


def _conditions(window: HistoryWindow) -> list[ColumnElement[bool]]:
    # Only what this app sent and that is still up; the later reconciliation
    # job will set these, and nothing here has to change when it does.
    conditions: list[ColumnElement[bool]] = [
        PublishedPost.quote_id.is_not(None),
        PublishedPost.origin == "system",
        PublishedPost.status == "live",
    ]
    if window.platform:
        conditions.append(PublishedPost.platform == window.platform)
    if window.since is not None:
        conditions.append(PublishedPost.posted_at >= window.since)
    if window.until is not None:
        conditions.append(PublishedPost.posted_at < window.until)
    return conditions


def _post_key() -> ColumnElement:
    # One post can reach several platforms; a backfilled row whose scheduled
    # post is gone still counts once, keyed by its own id.
    return func.coalesce(PublishedPost.post_id, -PublishedPost.id)


def aggregate(window: HistoryWindow) -> Subquery:
    """Per quote: how many posts and when last, inside the window."""
    return (
        select(
            PublishedPost.quote_id.label("quote_id"),
            func.count(func.distinct(_post_key())).label("times"),
            func.max(PublishedPost.posted_at).label("last"),
        )
        .where(*_conditions(window))
        .group_by(PublishedPost.quote_id)
        .subquery()
    )


async def for_quotes(session: AsyncSession, quote_ids: list[int]) -> dict[int, QuoteHistory]:
    """The whole history (no window) of the quotes on one page."""
    if not quote_ids:
        return {}

    rows = await session.execute(
        select(
            PublishedPost.quote_id,
            PublishedPost.platform,
            func.count(func.distinct(_post_key())),
            func.max(PublishedPost.posted_at),
        )
        .where(*_conditions(HistoryWindow()), PublishedPost.quote_id.in_(quote_ids))
        .group_by(PublishedPost.quote_id, PublishedPost.platform)
    )

    result: dict[int, QuoteHistory] = {}
    for quote_id, platform, count, last in rows:
        entry = result.setdefault(quote_id, QuoteHistory())
        entry.platforms[platform] = count
        entry.last = last if entry.last is None or last > entry.last else entry.last

    # A quote's total is its distinct posts, not the sum across platforms.
    totals = await session.execute(
        select(PublishedPost.quote_id, func.count(func.distinct(_post_key())))
        .where(*_conditions(HistoryWindow()), PublishedPost.quote_id.in_(quote_ids))
        .group_by(PublishedPost.quote_id)
    )
    for quote_id, count in totals:
        result[quote_id].times = count
    return result
