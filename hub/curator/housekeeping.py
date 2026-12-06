"""Pruning old articles so the local database does not grow without end.

Never pruned: articles the operator rated (their own 1-5, not the automatic
score) or posted -- the training data, and the whole reason the curator keeps its
own database -- and ones ticked "Prevent prune". Everything else goes once older,
from when it was gathered, than its kind allows:

- a copy of a story kept elsewhere (``duplicate_of_id``): ``COPY_DAYS``; it was
  never scored or shown, and its outlet is first noted on the kept story;
- an ordinary article: ``PRUNE_AFTER_DAYS`` (the ``days`` argument);
- one "For you" recommended (best match ``FOR_YOU_KEEP_FROM``+): ``FOR_YOU_DAYS``;
- one recommended and judged of lasting interest when scored: ``TIMELESS_DAYS``,
  and at most ``TIMELESS_CAP`` of those past ``FOR_YOU_DAYS``, the oldest first.

Photos go too, but only files: a rejected or cancelled post past the cutoff
drops its photos (its words stay, as training data), and a file in
``data/media`` that no post names any more is deleted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator import media
from hub.curator.collection import prune_trends
from hub.curator.models import Article, ArticleRating, ArticleScore, PublishedPost, Source
from hub.curator.scoring import SHELF_LASTING
from hub.curator.timeutils import utcnow

#: The operator's numbers.
COPY_DAYS = 3
FOR_YOU_DAYS = 30
#: The top quarter: a best match of 75 ranks above three quarters of its week.
FOR_YOU_KEEP_FROM = 75.0
TIMELESS_DAYS = 180
TIMELESS_CAP = 500


@dataclass
class PruneResult:
    articles: int = 0
    trends: int = 0
    photos: int = 0
    #: What the articles were, for the dry run and the log.
    copies: int = 0
    ordinary: int = 0
    for_you: int = 0
    timeless: int = 0
    #: Timeless ones past the cap, oldest first.
    over_cap: int = 0
    #: "Prevent prune" ticks cleared because the story now has a post.
    ticks_cleared: int = 0


#: A photo file no post names is left this long, in case the request that
#: wrote it has not committed its post yet.
PHOTO_GRACE = timedelta(days=1)


async def _ids(session: AsyncSession, query) -> list[int]:
    return list((await session.scalars(query)).all())


async def _note_outlets(session: AsyncSession, copy_ids: list[int], doomed: set[int]) -> None:
    """Record each pruned copy's outlet on the story it was a copy of, so "also
    reported by" outlives the copies."""
    rows = []
    for start in range(0, len(copy_ids), 500):
        rows += (await session.execute(
            select(Article.duplicate_of_id, Source.name)
            .join(Source, Source.id == Article.source_id)
            .where(Article.id.in_(copy_ids[start : start + 500]))
        )).all()
    by_original: dict[int, list[str]] = {}
    for original, name in rows:
        if original is not None and original not in doomed:
            by_original.setdefault(original, []).append(name)
    # In chunks, not a load per story: the first prune notes thousands.
    originals = list(by_original)
    for start in range(0, len(originals), 500):
        noted = dict((await session.execute(
            select(Article.id, Article.also_reported)
            .where(Article.id.in_(originals[start : start + 500]))
        )).all())
        changes = []
        for original, before in noted.items():
            merged = list(before or [])
            merged += [name for name in by_original[original] if name not in merged]
            changes.append({"id": original, "also_reported": merged})
        if changes:
            await session.execute(update(Article), changes)


async def prune(
    session: AsyncSession, days: int, *, now: datetime | None = None, dry_run: bool = False
) -> PruneResult:
    now = now or utcnow()
    cutoff = now - timedelta(days=days)
    result = PruneResult()

    has_post = exists().where(PublishedPost.article_id == Article.id)
    prunable = and_(
        ~exists().where(ArticleRating.article_id == Article.id),
        ~has_post,
        Article.keep_from_prune.is_(False),
    )
    original = Article.duplicate_of_id.is_(None)
    recommended = Article.for_you_best >= FOR_YOU_KEEP_FROM
    lasting = exists().where(
        ArticleScore.article_id == Article.id, ArticleScore.shelf_life == SHELF_LASTING
    )

    def older_than(n: int):
        return Article.fetched_at < now - timedelta(days=n)

    copies = await _ids(session, select(Article.id).where(
        prunable, ~original, older_than(COPY_DAYS)))
    ordinary = await _ids(session, select(Article.id).where(
        prunable, original, Article.fetched_at < cutoff,
        or_(Article.for_you_best.is_(None), ~recommended)))
    for_you = await _ids(session, select(Article.id).where(
        prunable, original, recommended, ~lasting, older_than(FOR_YOU_DAYS)))
    timeless = await _ids(session, select(Article.id).where(
        prunable, original, recommended, lasting, older_than(TIMELESS_DAYS)))
    # Past the 30 days only being timeless keeps one; of those, the newest 500 stay.
    over_cap = await _ids(session, select(Article.id).where(
        prunable, original, recommended, lasting, older_than(FOR_YOU_DAYS),
        ~older_than(TIMELESS_DAYS),
    ).order_by(Article.fetched_at.desc(), Article.id.desc()).offset(TIMELESS_CAP))

    result.copies, result.ordinary, result.for_you = len(copies), len(ordinary), len(for_you)
    result.timeless, result.over_cap = len(timeless), len(over_cap)
    ids = [*copies, *ordinary, *for_you, *timeless, *over_cap]
    if dry_run:
        result.articles = len(ids)
        return result

    # The tick has done its job once a post keeps the story for good.
    cleared = await session.execute(
        update(Article).where(Article.keep_from_prune.is_(True), has_post).values(keep_from_prune=False)
    )
    result.ticks_cleared = cleared.rowcount or 0
    await _note_outlets(session, copies, set(ids))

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
