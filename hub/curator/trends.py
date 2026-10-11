"""What the Trending panel and page read: one board per platform.

Never merged. Each board is the newest batch that platform gave (within a
day), in the platform's own order, because a rank on Bluesky and a rank on
Reddit are not the same kind of number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from curator.collectors.trend_feeds import NEWS_CATEGORIES, label_for
from curator.models import Trend
from curator.timeutils import utcnow

#: A board older than this is not "now" any more.
FRESH = timedelta(days=1)


@dataclass
class Board:
    key: str
    label: str
    detected_at: datetime
    items: list[Trend] = field(default_factory=list)
    #: How many the lens hid, so a board that looks short can say why.
    hidden: int = 0
    error: str | None = None


async def boards(
    session: AsyncSession,
    *,
    news_only: bool = False,
    per_board: int = 10,
    errors: dict[str, dict] | None = None,
    now: datetime | None = None,
) -> list[Board]:
    """The current board of every platform that has one.

    ``news_only`` keeps trends the platform or the feed calls news or
    politics, and drops a board with none left. ``errors`` is the ``feeds``
    mapping of the collection status, to show a platform that is failing.
    """
    now = now or utcnow()
    latest = dict(
        (
            await session.execute(
                select(Trend.source, func.max(Trend.detected_at)).group_by(Trend.source)
            )
        ).all()
    )
    result: list[Board] = []
    for key, detected_at in sorted(latest.items()):
        if detected_at < now - FRESH:
            continue
        rows = list(
            (
                await session.scalars(
                    select(Trend)
                    .where(Trend.source == key, Trend.detected_at == detected_at)
                    .order_by(Trend.rank, Trend.id)
                )
            ).all()
        )
        kept = [t for t in rows if not news_only or (t.category in NEWS_CATEGORIES)]
        if news_only and not kept:
            continue
        result.append(
            Board(
                key=key,
                label=label_for(key),
                detected_at=detected_at,
                items=kept[:per_board],
                hidden=len(rows) - len(kept),
                error=((errors or {}).get(key) or {}).get("error"),
            )
        )
    # News first: stories before search terms and hashtags.
    result.sort(key=lambda b: (not any(t.category in NEWS_CATEGORIES for t in b.items), b.label))
    return result
