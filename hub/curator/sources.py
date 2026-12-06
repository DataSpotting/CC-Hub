"""Removing a source for good.

A source with articles cannot just be deleted: its articles point at it, and
each may carry a score, ratings, duplicates and posts. This takes all of that
with it, except what must outlive an article: a post keeps existing (its
``article_id`` is cleared), and an article that only duplicated one of these
is promoted to stand on its own.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.models import (
    AppState,
    Article,
    ArticleRating,
    ArticleScore,
    PublishedPost,
    Source,
)
from hub.curator.timeutils import utcnow

#: Names the operator deleted. ``seed`` skips them, or the next run of it
#: would quietly put back every source that was removed on purpose; and
#: ``ingest`` stores nothing credited to a deleted publisher, or the next
#: search naming that outlet would make it again. Adding a source by that
#: name on the Sources page takes it off the list.
DELETED_SOURCES_KEY = "deleted_sources"

#: SQLite caps the variables in one statement; ids go in a few hundred at a time.
CHUNK = 500


@dataclass
class SourceUsage:
    articles: int = 0
    rated: int = 0
    posts: int = 0


async def usage(session: AsyncSession, source_id: int) -> SourceUsage:
    """What deleting this source would take with it."""
    ids = select(Article.id).where(Article.source_id == source_id)
    return SourceUsage(
        articles=await session.scalar(
            select(func.count()).select_from(Article).where(Article.source_id == source_id)
        )
        or 0,
        rated=await session.scalar(
            select(func.count(func.distinct(ArticleRating.article_id))).where(
                ArticleRating.article_id.in_(ids)
            )
        )
        or 0,
        posts=await session.scalar(
            select(func.count()).select_from(PublishedPost).where(PublishedPost.article_id.in_(ids))
        )
        or 0,
    )


async def deleted_names(session: AsyncSession) -> set[str]:
    row = await session.get(AppState, DELETED_SOURCES_KEY)
    return set((row.value or {}).get("names", [])) if row is not None else set()


async def _remember(session: AsyncSession, name: str) -> None:
    names = sorted(await deleted_names(session) | {name})
    row = await session.get(AppState, DELETED_SOURCES_KEY)
    if row is None:
        session.add(AppState(key=DELETED_SOURCES_KEY, value={"names": names}, updated_at=utcnow()))
    else:
        row.value = {"names": names}
        row.updated_at = utcnow()


async def forget_deleted(session: AsyncSession, name: str) -> None:
    """Take a name off the deleted list: the operator has added it back."""
    names = await deleted_names(session)
    if name in names:
        row = await session.get(AppState, DELETED_SOURCES_KEY)
        row.value = {"names": sorted(names - {name})}
        row.updated_at = utcnow()


async def delete_source(session: AsyncSession, source: Source) -> SourceUsage:
    """Delete the source and its articles. Commits. Returns what went."""
    taken = await usage(session, source.id)
    ids = list((await session.scalars(select(Article.id).where(Article.source_id == source.id))).all())
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start : start + CHUNK]
        # Not left to the database's ON DELETE: SQLite only honours it when
        # foreign keys are switched on for the connection.
        await session.execute(
            update(Article).where(Article.duplicate_of_id.in_(chunk)).values(duplicate_of_id=None)
        )
        await session.execute(
            update(PublishedPost).where(PublishedPost.article_id.in_(chunk)).values(article_id=None)
        )
        await session.execute(delete(ArticleRating).where(ArticleRating.article_id.in_(chunk)))
        await session.execute(delete(ArticleScore).where(ArticleScore.article_id.in_(chunk)))
        await session.execute(delete(Article).where(Article.id.in_(chunk)))
    await _remember(session, source.name)
    await session.execute(delete(Source).where(Source.id == source.id))
    await session.commit()
    return taken
