"""Quote rotation.

The selection rule is least-recently-used, then least-used, among quotes whose
cooldown has expired. That drains the pool evenly instead of letting a handful
of quotes dominate, which is the failure mode of picking at random.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from hub.posting.models import Author, AuthorImage, Quote
from hub.posting.timeutils import utcnow

logger = logging.getLogger(__name__)

#: What format_quote_text() adds around a quote: two quotation marks, two
#: newlines, an em-dash and a space. The length cap applies to the posted
#: text, so the filter has to account for the wrapper and the author's name.
QUOTE_WRAPPER_CHARS = 6
#: The same wrapper in UTF-8 bytes: the curly quotes and the em-dash are three
#: bytes each, so 3 + 3 + 2 + 3 + 1.
QUOTE_WRAPPER_BYTES = 12


@dataclass(frozen=True)
class QuotePool:
    """Which quotes a post draws from: one author (Compose), or any of several
    authors plus every author in some fields (a schedule). Empty is everyone."""

    author_id: int | None = None
    author_ids: tuple[int, ...] = ()
    author_fields: tuple[str, ...] = ()

    @classmethod
    def from_options(cls, options: dict | None) -> QuotePool:
        options = options or {}
        single = options.get("author_id")
        return cls(
            author_id=int(single) if isinstance(single, int) or str(single or "").isdigit() else None,
            author_ids=tuple(int(a) for a in options.get("author_ids") or [] if str(a).isdigit()),
            author_fields=tuple(str(f) for f in options.get("author_fields") or []),
        )

    def conditions(self) -> list:
        """WHERE clauses; the query must have Author joined."""
        if self.author_id is not None:
            return [Quote.author_id == self.author_id]
        either = []
        if self.author_ids:
            either.append(Quote.author_id.in_(self.author_ids))
        if self.author_fields:
            either.append(Author.field.in_(self.author_fields))
        return [or_(*either)] if either else []


def _available(cutoff: datetime):
    return or_(Quote.last_posted.is_(None), Quote.last_posted < cutoff)


async def select_quote(
    session: AsyncSession,
    *,
    cooldown_days: int = 180,
    author_id: int | None = None,
    pool: QuotePool | None = None,
    rotation: str = "pool",
    recent_authors: list[int] | None = None,
    exclude_ids: set[int] | None = None,
    max_chars: int | None = None,
    max_bytes: int | None = None,
) -> Quote | None:
    """Pick the next quote to post, or None if the pool is exhausted.

    None is a real outcome, not an error: it means every active quote has been
    posted inside the cooldown window. The caller surfaces that as a skipped
    post with an explanation rather than a failure.

    ``max_chars`` is the tightest limit among the platforms the post targets.
    Without it a 700-character quote gets picked for a post that includes
    Bluesky, travels all the way to the adapter, and is rejected there as
    invalid content -- a failed post when the pool almost certainly held a
    shorter quote that would have worked.

    ``rotation="authors"`` gives each author in the pool a turn: the author
    who was posted longest ago (and has a quote available) goes next, and
    only then is one of their quotes chosen as usual. ``recent_authors`` lets
    a preview, which posts nothing, say who it has already "used", oldest
    first.
    """
    pool = pool or QuotePool(author_id=author_id)
    cutoff = utcnow() - timedelta(days=cooldown_days)

    if rotation == "authors":
        turn = await _next_author(
            session, pool, cutoff, exclude_ids=exclude_ids, max_chars=max_chars,
            max_bytes=max_bytes,
            recent_authors=recent_authors or [],
        )
        if turn is None:
            return None
        pool = QuotePool(author_id=turn)

    query = (
        select(Quote)
        .join(Author, Quote.author_id == Author.id)
        .options(joinedload(Quote.author))
        .where(Quote.status == "active", _available(cutoff), *pool.conditions())
        .order_by(
            # Never-posted quotes first, then least-used, then oldest.
            Quote.last_posted.is_(None).desc(),
            Quote.times_posted.asc(),
            Quote.last_posted.asc(),
            # Break ties randomly so equal candidates do not always resolve
            # to the lowest id.
            func.random(),
        )
        .limit(1)
    )
    if exclude_ids:
        query = query.where(Quote.id.notin_(exclude_ids))
    query = query.where(*_within_length(max_chars, max_bytes))

    return (await session.execute(query)).unique().scalar_one_or_none()


async def _next_author(
    session: AsyncSession,
    pool: QuotePool,
    cutoff: datetime,
    *,
    exclude_ids: set[int] | None,
    max_chars: int | None,
    recent_authors: list[int],
    max_bytes: int | None = None,
) -> int | None:
    """Whose turn it is: the author in the pool posted longest ago, among
    those with a quote that could go out now."""
    usable = and_(_available(cutoff), Quote.id.notin_(exclude_ids) if exclude_ids else true())
    query = (
        select(Quote.author_id, func.max(Quote.last_posted))
        .join(Author, Quote.author_id == Author.id)
        .where(Quote.status == "active", *pool.conditions())
        .group_by(Quote.author_id)
        .having(func.sum(case((usable, 1), else_=0)) > 0)
    )
    query = query.where(*_within_length(max_chars, max_bytes))
    rows = [(author_id, last) for author_id, last in (await session.execute(query)).all()]
    if not rows:
        return None
    # Shuffled first so authors on equal terms (never posted, say) do not
    # always go in id order; the sort is stable.
    random.shuffle(rows)
    order = {author_id: i for i, author_id in enumerate(recent_authors)}

    def key(row):
        author_id, last = row
        if author_id in order:
            return (1, order[author_id], datetime.min)
        return (0, 0, last or datetime.min)

    return min(rows, key=key)[0]


def _within_length(max_chars: int | None, max_bytes: int | None = None) -> list:
    """Conditions for quotes whose *posted* form fits, wrapper and attribution
    included: in characters, and in bytes where a platform counts those."""
    conditions = []
    if max_chars is not None:
        conditions.append(
            func.char_length(Quote.text) + func.char_length(Author.name) + QUOTE_WRAPPER_CHARS
            <= max_chars
        )
    if max_bytes is not None:
        conditions.append(
            func.octet_length(Quote.text) + func.octet_length(Author.name) + QUOTE_WRAPPER_BYTES
            <= max_bytes
        )
    return conditions


@dataclass
class PoolStatus:
    """How much runway the rotation has left."""

    total_active: int
    available_now: int
    #: When the pool next has something, if it is empty right now.
    next_available_at: datetime | None = None
    #: How many authors the pool covers.
    authors: int = 0

    @property
    def exhausted(self) -> bool:
        return self.available_now == 0


async def pool_status(
    session: AsyncSession,
    *,
    cooldown_days: int = 180,
    author_id: int | None = None,
    pool: QuotePool | None = None,
    max_chars: int | None = None,
    max_bytes: int | None = None,
) -> PoolStatus:
    """Used by the dashboard to warn before the pool actually runs dry.

    Takes ``max_chars`` for the same reason selection does: counting quotes
    that are too long to post would overstate the runway.
    """
    pool = pool or QuotePool(author_id=author_id)
    cutoff = utcnow() - timedelta(days=cooldown_days)
    where = [Quote.status == "active", *pool.conditions()]
    where.extend(_within_length(max_chars, max_bytes))

    def counted(*extra):
        return (
            select(func.count())
            .select_from(Quote)
            .join(Author, Quote.author_id == Author.id)
            .where(*where, *extra)
        )

    total = (await session.execute(counted())).scalar_one()
    available = (await session.execute(counted(_available(cutoff)))).scalar_one()
    authors = (
        await session.execute(
            select(func.count(func.distinct(Quote.author_id)))
            .join(Author, Quote.author_id == Author.id)
            .where(*where)
        )
    ).scalar_one()

    next_at = None
    if available == 0 and total > 0:
        oldest_posted = (
            await session.execute(
                select(func.min(Quote.last_posted))
                .join(Author, Quote.author_id == Author.id)
                .where(*where)
            )
        ).scalar_one()
        if oldest_posted is not None:
            next_at = oldest_posted + timedelta(days=cooldown_days)

    return PoolStatus(
        total_active=total, available_now=available, next_available_at=next_at, authors=authors
    )


async def select_author_image(
    session: AsyncSession, author_id: int
) -> AuthorImage | None:
    """Pick the next photo for an author, least-recently-used first.

    The same shape as quote selection, so a photo pool cycles evenly rather
    than reusing whichever row happens to sort first.
    """
    return (
        await session.execute(
            select(AuthorImage)
            .where(AuthorImage.author_id == author_id)
            .order_by(
                AuthorImage.last_used.is_(None).desc(),
                AuthorImage.last_used.asc(),
                AuthorImage.times_used.asc(),
                func.random(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


async def get_or_create_author_flagged(
    session: AsyncSession, name: str
) -> tuple[Author, bool]:
    """Look up an author by name, creating them if needed.

    The flag is True when this call created the author, for callers that have
    details to give a new author and must not overwrite an existing one's.
    """
    clean = name.strip()
    if not clean:
        raise ValueError("Author name cannot be blank")

    author = (
        await session.execute(select(Author).where(Author.name == clean))
    ).scalar_one_or_none()

    created = author is None
    if author is None:
        author = Author(name=clean)
        session.add(author)
        await session.flush()

    return author, created


async def get_or_create_author(session: AsyncSession, name: str) -> Author:
    """Look up an author by name, creating them if needed."""
    return (await get_or_create_author_flagged(session, name))[0]
