"""What the Ratings page reads."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.models import Article, OutletRating, Source, SourceBridge
from hub.curator.ratings.normalise import name_key

PAGE_LIMIT = 100
SEARCH_LIMIT = 30


@dataclass(frozen=True)
class UnratedSource:
    id: int
    name: str
    source_type: str
    articles: int


async def unrated_sources(
    session: AsyncSession, *, text: str | None = None, limit: int = PAGE_LIMIT
) -> tuple[list[UnratedSource], int]:
    """Sources with articles but no usable reliability rating, busiest first.

    These are the ones whose articles go unscored. The second value is how many
    there are in all, since only ``limit`` are listed.
    """
    query = (
        select(Source.id, Source.name, Source.source_type, func.count(Article.id).label("n"))
        .join(Article, Article.source_id == Source.id)
        .outerjoin(OutletRating, OutletRating.id == Source.outlet_rating_id)
        .where(OutletRating.reliability_score.is_(None))
        .group_by(Source.id)
    )
    if text and text.strip():
        # icontains: SQLite's LIKE ignored case and the page was built on it;
        # PostgreSQL's does not.
        query = query.where(Source.name.icontains(text.strip()))
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.execute(query.order_by(func.count(Article.id).desc(), Source.name).limit(limit))
    return [UnratedSource(*row) for row in rows.all()], int(total or 0)


async def rated_count(session: AsyncSession) -> int:
    """Sources with articles whose outlet has a reliability rating."""
    return int(await session.scalar(
        select(func.count(func.distinct(Source.id)))
        .join(Article, Article.source_id == Source.id)
        .join(OutletRating, OutletRating.id == Source.outlet_rating_id)
        .where(OutletRating.reliability_score.is_not(None))
    ) or 0)


async def search_outlets(
    session: AsyncSession, text: str, limit: int = SEARCH_LIMIT
) -> list[OutletRating]:
    """Stored outlets whose name or address contains ``text``."""
    raw = (text or "").strip().lower()
    if not raw:
        return []
    clauses = [OutletRating.domain.icontains(raw)]
    key = name_key(raw)
    if key:
        clauses.append(OutletRating.name_key.icontains(key))
    rows = await session.scalars(
        select(OutletRating).where(or_(*clauses)).order_by(OutletRating.outlet_name).limit(limit)
    )
    return list(rows)


async def bridged_sources(session: AsyncSession) -> list[tuple[Source, OutletRating]]:
    """Every source tied to an outlet by a bridge, with the outlet, by name."""
    bridges = {
        b.name_key: b for b in await session.scalars(select(SourceBridge))
    }
    if not bridges:
        return []
    out: list[tuple[Source, OutletRating]] = []
    for source in await session.scalars(select(Source).order_by(Source.name)):
        bridge = bridges.get(name_key(source.name))
        if bridge is None:
            continue
        rating = await session.scalar(
            select(OutletRating).where(
                OutletRating.provider == bridge.provider,
                OutletRating.provider_id == bridge.provider_id,
            )
        )
        if rating is not None:
            out.append((source, rating))
    return out
