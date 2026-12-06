"""Writing rating rows to the database."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.models import OutletRating
from hub.curator.ratings.rows import RatingRow


@dataclass
class StoreResult:
    added: int = 0
    updated: int = 0
    unchanged: int = 0


async def upsert_rows(
    session: AsyncSession, rows: list[RatingRow], *, now: datetime
) -> StoreResult:
    """Insert new outlets and refresh changed ones, keyed on (provider, provider_id).

    Safe to run twice: an unchanged outlet is left alone, ``retrieved_at``
    included, so the date still says when the provider last *said* something
    different. An outlet missing from a newer file is kept, not deleted -- a
    provider dropping a listing is not evidence the old rating was wrong, and
    a partial file must not erase the rest.
    """
    result = StoreResult()
    for provider in sorted({row.provider for row in rows}):
        existing = {
            rating.provider_id: rating
            for rating in await session.scalars(
                select(OutletRating).where(OutletRating.provider == provider)
            )
        }
        for row in (r for r in rows if r.provider == provider):
            values = asdict(row)
            current = existing.get(row.provider_id)
            if current is None:
                session.add(OutletRating(**values, retrieved_at=now))
                result.added += 1
                continue
            changed = False
            for column, value in values.items():
                if getattr(current, column) != value:
                    setattr(current, column, value)
                    changed = True
            if changed:
                current.retrieved_at = now
                result.updated += 1
            else:
                result.unchanged += 1
    await session.commit()
    return result
