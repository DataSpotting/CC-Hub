"""Break the bubble: reliable reporting on what everyone is talking about.

"For you" ranks by resemblance to what the operator liked, which narrows. This
view is the counterweight, and ignores taste on purpose: only outlets with a
high factual-reporting rating (MBFC's "high" band or better), never a
newsletter, and the stories on topics trending on several boards at once come
first. Rated and posted stories are left out, as in For you, so rating one
(which feeds For you) takes it off the list.

Nothing here is stored: it is a view of the last week, worked out when asked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator import trends
from hub.curator.models import (
    EMAIL_SOURCE,
    Article,
    ArticleRating,
    OutletRating,
    PublishedPost,
    Source,
)
from hub.curator.ratings.normalise import BAND_SCORE_RANGES
from hub.curator.timeutils import utcnow

DAYS = 7
#: "High" and "very high": a reliability score above the high band's floor.
HIGH_FROM = BAND_SCORE_RANGES["high"][0]


@dataclass
class BubblePage:
    articles: list[Article] = field(default_factory=list)
    total: int = 0
    #: Article id -> the widely trending topic it is about.
    trending: dict[int, trends.Cluster] = field(default_factory=dict)
    #: The topics trending on enough boards, widest first.
    clusters: list[trends.Cluster] = field(default_factory=list)


def _order(article: Article, matched: dict[int, trends.Cluster], rank: dict[int, int]):
    """Trending-wide stories first (the widest topic, then the one the trend
    boards rank higher), then every story by the outlet's reliability, newest."""
    cluster = matched.get(article.id)
    reliability = article.source.rating.reliability_score if article.source.rating else 0.0
    when = (article.published_at or article.fetched_at).timestamp()
    if cluster is None:
        return (1, 0, 0, -reliability, -when)
    return (0, -len(cluster.boards), rank[cluster.id], -reliability, -when)


async def bubble(
    session: AsyncSession,
    *,
    wide_boards: int = 3,
    page: int = 1,
    page_size: int = 50,
    now: datetime | None = None,
) -> BubblePage:
    now = now or utcnow()
    rated = exists().where(ArticleRating.article_id == Article.id)
    posted = exists().where(PublishedPost.article_id == Article.id)
    candidates = list(
        (
            await session.scalars(
                select(Article)
                .join(Source, Source.id == Article.source_id)
                .join(OutletRating, OutletRating.id == Source.outlet_rating_id)
                .where(
                    Source.source_type != EMAIL_SOURCE,
                    OutletRating.reliability_score > HIGH_FROM,
                    Article.duplicate_of_id.is_(None),
                    Article.fetched_at >= now - timedelta(days=DAYS),
                    ~rated,
                    ~posted,
                )
            )
        )
        .unique()
        .all()
    )
    wide = await trends.clusters(session, min_boards=wide_boards, now=now)
    matched = trends.match_articles(candidates, wide)
    rank = {cluster.id: index for index, cluster in enumerate(wide)}
    candidates.sort(key=lambda a: _order(a, matched, rank))
    start = (max(page, 1) - 1) * page_size
    shown = candidates[start : start + page_size]
    return BubblePage(
        articles=shown,
        total=len(candidates),
        trending={a.id: matched[a.id] for a in shown if a.id in matched},
        clusters=wide,
    )
