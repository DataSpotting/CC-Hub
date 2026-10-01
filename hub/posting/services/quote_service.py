"""Quote rotation.

The selection rule is least-recently-used, then least-used, among quotes whose
cooldown has expired. That drains the pool evenly instead of letting a handful
of quotes dominate, which is the failure mode of picking at random.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models import Author, AuthorImage, Quote
from app.timeutils import utcnow

logger = logging.getLogger(__name__)

#: What format_quote_text() adds around a quote: two quotation marks, two
#: newlines, an em-dash and a space. The length cap applies to the posted
#: text, so the filter has to account for the wrapper and the author's name.
QUOTE_WRAPPER_CHARS = 6


async def select_quote(
    session: AsyncSession,
    *,
    cooldown_days: int = 180,
    author_id: int | None = None,
    exclude_ids: set[int] | None = None,
    max_chars: int | None = None,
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
    """
    cutoff = utcnow() - timedelta(days=cooldown_days)

    query = (
        select(Quote)
        .options(joinedload(Quote.author))
        .where(
            Quote.status == "active",
            or_(Quote.last_posted.is_(None), Quote.last_posted < cutoff),
        )
        .order_by(
            # Never-posted quotes first, then least-used, then oldest.
            Quote.last_posted.is_(None).desc(),
            Quote.times_posted.asc(),
            Quote.last_posted.asc(),
            # Break ties randomly so equal candidates do not always resolve
            # to the lowest id.
            func.rand(),
        )
        .limit(1)
    )

    if author_id is not None:
        query = query.where(Quote.author_id == author_id)

    if exclude_ids:
        query = query.where(Quote.id.notin_(exclude_ids))

    if max_chars is not None:
        query = query.join(Author).where(_within_length(max_chars))

    return (await session.execute(query)).unique().scalar_one_or_none()


def _within_length(max_chars: int):
    """Quotes whose *posted* form fits, wrapper and attribution included."""
    return (
        func.char_length(Quote.text)
        + func.char_length(Author.name)
        + QUOTE_WRAPPER_CHARS
    ) <= max_chars


@dataclass
class PoolStatus:
    """How much runway the rotation has left."""

    total_active: int
    available_now: int
    #: When the pool next has something, if it is empty right now.
    next_available_at: datetime | None = None

    @property
    def exhausted(self) -> bool:
        return self.available_now == 0


async def pool_status(
    session: AsyncSession,
    *,
    cooldown_days: int = 180,
    author_id: int | None = None,
    max_chars: int | None = None,
) -> PoolStatus:
    """Used by the dashboard to warn before the pool actually runs dry.

    Takes ``max_chars`` for the same reason selection does: counting quotes
    that are too long to post would overstate the runway.
    """
    cutoff = utcnow() - timedelta(days=cooldown_days)

    base = select(func.count()).select_from(Quote).where(Quote.status == "active")
    if author_id is not None:
        base = base.where(Quote.author_id == author_id)
    if max_chars is not None:
        base = base.join(Author).where(_within_length(max_chars))

    total = (await session.execute(base)).scalar_one()

    available_query = base.where(
        or_(Quote.last_posted.is_(None), Quote.last_posted < cutoff)
    )
    available = (await session.execute(available_query)).scalar_one()

    next_at = None
    if available == 0 and total > 0:
        oldest = select(func.min(Quote.last_posted)).where(Quote.status == "active")
        if author_id is not None:
            oldest = oldest.where(Quote.author_id == author_id)
        if max_chars is not None:
            oldest = oldest.join(Author).where(_within_length(max_chars))
        oldest_posted = (await session.execute(oldest)).scalar_one()
        if oldest_posted is not None:
            next_at = oldest_posted + timedelta(days=cooldown_days)

    return PoolStatus(
        total_active=total, available_now=available, next_available_at=next_at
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
                func.rand(),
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
