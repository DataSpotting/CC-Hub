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

from curator import subreddits
from curator.collectors.trend_feeds import LOCAL, NEWS_CATEGORIES, label_for
from curator.models import Trend, TrendCluster
from curator.timeutils import utcnow
from curator.words import tokens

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


#: Which categories each view shows. "all" shows everything.
LENSES = {"news": NEWS_CATEGORIES, "local": (LOCAL,)}


async def boards(
    session: AsyncSession,
    *,
    news_only: bool = False,
    lens: str | None = None,
    per_board: int = 10,
    errors: dict[str, dict] | None = None,
    now: datetime | None = None,
) -> list[Board]:
    """The current board of every platform that has one.

    ``lens`` is "news" (news and politics), "local" or "all"; ``news_only`` is
    the older spelling of "news". A lens drops a board with nothing left in it.
    ``errors`` is the ``feeds`` mapping of the collection status, to show a
    platform that is failing. A subreddit removed on the Trending page is
    hidden at once rather than lingering until its last batch is a day old.
    """
    now = now or utcnow()
    wanted = LENSES.get(lens or ("news" if news_only else "all"))
    listed = await subreddits.known_names(session)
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
        if key.startswith("reddit-") and listed is not None and key[7:] not in listed:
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
        kept = [t for t in rows if wanted is None or t.category in wanted]
        if wanted is not None and not kept:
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


# --- Topics found on several boards --------------------------------------------


@dataclass
class Cluster:
    id: int
    label: str
    detected_at: datetime
    boards: list[str]
    platforms: int
    method: str
    #: The grouped items, in board order, for the links.
    items: list[Trend] = field(default_factory=list)


@dataclass(frozen=True)
class ClusterTrend:
    """A cluster shaped like a ``Trend`` so ``trend_boost_for`` can use it."""

    name: str
    rank: int
    boards: int = 2


async def clusters(
    session: AsyncSession,
    *,
    min_boards: int = 2,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[Cluster]:
    """The topics on two or more boards in the newest run, widest first."""
    now = now or utcnow()
    latest = await session.scalar(select(func.max(TrendCluster.detected_at)))
    if latest is None or latest < now - FRESH:
        return []
    rows = (
        await session.scalars(
            select(TrendCluster)
            .where(TrendCluster.detected_at == latest)
            .order_by(TrendCluster.score.desc(), TrendCluster.id)
        )
    ).all()
    result: list[Cluster] = []
    for row in rows:
        if len(row.boards) < min_boards:
            continue
        items = list(
            (await session.scalars(select(Trend).where(Trend.id.in_(row.members)).order_by(Trend.source, Trend.rank))).all()
        )
        result.append(Cluster(row.id, row.label, row.detected_at, list(row.boards), row.platforms, row.method, items))
        if limit and len(result) >= limit:
            break
    return result


async def cluster_trends(
    session: AsyncSession, now: datetime, *, window: timedelta, wide: int
) -> list[ClusterTrend]:
    """Recent topics as trends for the score's boost: on ``wide`` boards or more
    the full boost, on two a lesser one (see ``scoring.trend_boost_for``)."""
    rows = (
        await session.scalars(select(TrendCluster).where(TrendCluster.detected_at >= now - window))
    ).all()
    out = []
    for row in rows:
        boxes = len(row.boards)
        out.append(ClusterTrend(row.label, 1 if boxes >= wide else 15, boxes))
    return out


def match_articles(articles, found: list[Cluster]) -> dict[int, Cluster]:
    """Which of ``articles`` are about a topic trending on several boards.

    The same rule as the score's trend match: every significant word of the
    label is in the article, and a single short word is too ambiguous to count.
    """
    needed = [(c, tokens(c.label)) for c in found]
    out: dict[int, Cluster] = {}
    for article in articles:
        words = tokens(f"{article.title} {article.summary or ''}")
        for cluster, wanted in needed:
            if wanted and not (len(wanted) == 1 and len(next(iter(wanted))) < 4) and wanted <= words:
                out[article.id] = cluster
                break
    return out
