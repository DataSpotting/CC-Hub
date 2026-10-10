"""What the rating page reads and writes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from curator.models import (
    Article,
    ArticleRating,
    ArticleScore,
    OutletRating,
    Source,
    Trend,
)
from curator.ratings.normalise import BAND_SCORE_RANGES
from curator.timeutils import utcnow

PAGE_SIZE = 50
MAX_FEEDBACK = 4_000


@dataclass
class ArticleFilters:
    topic_id: int | None = None
    min_score: float | None = None
    #: "yes", "no" or None for either.
    rated: str | None = None
    #: "yes", "no" or None for either.
    scored: str | None = None
    #: Only articles fetched within this many days.
    days: int | None = 7
    show_duplicates: bool = False
    #: A factual band from ``BAND_SCORE_RANGES``, "unrated", or None for any.
    mbfc: str | None = None
    page: int = 1


async def list_articles(
    session: AsyncSession, filters: ArticleFilters, *, now: datetime | None = None
) -> tuple[list[Article], int]:
    """A page of articles, best score first, and the total that match."""
    now = now or utcnow()
    query = select(Article).outerjoin(ArticleScore, ArticleScore.article_id == Article.id)
    has_rating = exists().where(ArticleRating.article_id == Article.id)

    if not filters.show_duplicates:
        query = query.where(Article.duplicate_of_id.is_(None))
    if filters.topic_id is not None:
        query = query.where(Article.topic_id == filters.topic_id)
    if filters.min_score is not None:
        query = query.where(ArticleScore.combined_score >= filters.min_score)
    if filters.rated == "yes":
        query = query.where(has_rating)
    elif filters.rated == "no":
        query = query.where(~has_rating)
    if filters.scored == "yes":
        query = query.where(ArticleScore.id.is_not(None))
    elif filters.scored == "no":
        query = query.where(ArticleScore.id.is_(None))
    if filters.days:
        query = query.where(Article.fetched_at >= now - timedelta(days=filters.days))
    if filters.mbfc:
        query = query.join(Source, Source.id == Article.source_id).outerjoin(
            OutletRating, OutletRating.id == Source.outlet_rating_id
        )
        if filters.mbfc == "unrated":
            query = query.where(OutletRating.reliability_score.is_(None))
        elif filters.mbfc in BAND_SCORE_RANGES:
            low, high = BAND_SCORE_RANGES[filters.mbfc]
            query = query.where(
                OutletRating.reliability_score > low, OutletRating.reliability_score <= high
            )

    total = await session.scalar(select(func.count()).select_from(query.subquery()))

    page = max(filters.page, 1)
    rows = await session.scalars(
        query.order_by(
            # Unscored last, then best first; ties to the newest.
            ArticleScore.combined_score.is_(None),
            ArticleScore.combined_score.desc(),
            Article.published_at.desc(),
            Article.id.desc(),
        )
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    )
    return list(rows.unique().all()), int(total or 0)


class RatingRejected(ValueError):
    pass


def _one_to_five(raw, label: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise RatingRejected(f"{label} must be a number from 1 to 5.") from None
    if not 1 <= value <= 5:
        raise RatingRejected(f"{label} must be from 1 to 5.")
    return value


async def rate_article(
    session: AsyncSession,
    article_id: int,
    interest,
    factuality,
    feedback: str | None,
    *,
    now: datetime | None = None,
) -> ArticleRating:
    """Record a rating. Rating again adds a row: the history is training data.

    The page shows the newest one; ``Article.latest_rating`` is that.
    """
    interest_value = _one_to_five(interest, "Interest")
    factuality_value = _one_to_five(factuality, "Factuality")
    if await session.scalar(select(Article.id).where(Article.id == article_id)) is None:
        raise RatingRejected("That article no longer exists.")
    # Queried rather than read off ``article.score``: an Article already in
    # the session may not have it loaded, and a lazy load cannot run here.
    model_version = await session.scalar(
        select(ArticleScore.model_version).where(ArticleScore.article_id == article_id)
    )

    rating = ArticleRating(
        article_id=article_id,
        interest=interest_value,
        factuality=factuality_value,
        feedback_text=((feedback or "").strip()[:MAX_FEEDBACK] or None),
        model_version=model_version,
        created_at=now or utcnow(),
    )
    session.add(rating)
    await session.commit()
    return rating


async def trending_now(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 20
) -> list[Trend]:
    """The most recent batch of trends, if it is less than a day old."""
    now = now or utcnow()
    latest = await session.scalar(select(func.max(Trend.detected_at)))
    if latest is None or latest < now - timedelta(days=1):
        return []
    return list(
        (
            await session.scalars(
                select(Trend)
                .where(Trend.detected_at == latest)
                .order_by(Trend.rank)
                .limit(limit)
            )
        ).all()
    )


async def counts(session: AsyncSession) -> dict[str, int]:
    articles = await session.scalar(
        select(func.count(Article.id)).where(Article.duplicate_of_id.is_(None))
    )
    scored = await session.scalar(select(func.count(ArticleScore.id)))
    rated = await session.scalar(select(func.count(func.distinct(ArticleRating.article_id))))
    return {"articles": articles or 0, "scored": scored or 0, "rated": rated or 0}
