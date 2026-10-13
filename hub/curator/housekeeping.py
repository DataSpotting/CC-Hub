"""Pruning old articles so the local database does not grow without end.

Rated articles are never pruned, nor ones that were posted: those are the
training data, and the whole reason the curator keeps its own database.

Photos go too, but only files: a rejected or cancelled post past the cutoff
drops its photos (its words stay, as training data), and a file in
``data/media`` that no post names any more is deleted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from curator import media
from curator.collection import prune_trends
from curator.models import Article, ArticleRating, PublishedPost
from curator.timeutils import utcnow


@dataclass
class PruneResult:
    articles: int = 0
    trends: int = 0
    photos: int = 0


#: A photo file no post names is left this long, in case the request that
#: wrote it has not committed its post yet.
PHOTO_GRACE = timedelta(days=1)


async def prune(
    session: AsyncSession, days: int, *, now: datetime | None = None, dry_run: bool = False
) -> PruneResult:
    now = now or utcnow()
    cutoff = now - timedelta(days=days)

    doomed = select(Article.id).where(
        Article.fetched_at < cutoff,
        ~exists().where(ArticleRating.article_id == Article.id),
        ~exists().where(PublishedPost.article_id == Article.id),
    )

    if dry_run:
        ids = (await session.scalars(doomed)).all()
        return PruneResult(articles=len(ids))

    ids = list((await session.scalars(doomed)).all())
    result = PruneResult()
    # Chunked: SQLite caps the number of bound parameters in one statement.
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        # A kept duplicate pointing at a pruned original just loses the link
        # (ON DELETE SET NULL); scores go with their article (CASCADE).
        deleted = await session.execute(delete(Article).where(Article.id.in_(chunk)))
        result.articles += deleted.rowcount or 0
    result.trends = await prune_trends(session, cutoff)

    finished = (
        await session.scalars(
            select(PublishedPost).where(
                PublishedPost.status.in_(("rejected", "cancelled")),
                PublishedPost.created_at < cutoff,
            )
        )
    ).all()
    for post in finished:
        if post.images:
            post.images = None
    await session.commit()
    referenced = {
        str(entry.get("file"))
        for images in (await session.scalars(select(PublishedPost.images))).all()
        for entry in images or []
        if isinstance(entry, dict) and entry.get("file")
    }
    result.photos = media.remove_unreferenced(referenced, older_than=now - PHOTO_GRACE)
    return result
