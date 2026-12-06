"""Tying sources to outlet ratings, and keeping that tie where queries can use it.

``match.ratings_for_source`` works out which rating a source has; this module
keeps the answer on the source row (``Source.outlet_rating_id``) so the article
list can filter on it and the scorer can skip an unrated outlet without a
lookup per article. Two things are the operator's, and neither is ever
overwritten by a rule:

- a **bridge** (``SourceBridge``): "this source is that rated outlet", made from
  the Ratings page and keyed by name, so it covers an outlet's future articles
  and survives the source row being recreated;
- a **manual rating**: for an outlet the outside rater has not rated (or that
  the operator trusts differently), stored as its own ``manual`` provider and
  bridged the same way, never mixed into another provider's rows.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.models import Article, ArticleScore, OutletRating, Source, SourceBridge
from hub.curator.ratings.match import OUTLET_SOURCE_TYPES, Match, ratings_for_source
from hub.curator.ratings.normalise import (
    MBFC_BANDS,
    MBFC_LEAN,
    band_for,
    label_key,
    mbfc_lean_score,
    mbfc_reliability_score,
    name_key,
)

MANUAL = "manual"

#: The labels the Ratings page offers, best first and left to right.
RELIABILITY_LABELS: tuple[str, ...] = tuple(label.title() for label, _, _ in MBFC_BANDS)
LEAN_LABELS: tuple[str, ...] = tuple(label.title() for label in MBFC_LEAN if label != "center")


class RatingRejected(ValueError):
    """A hand-entered rating that cannot be stored; the message says why."""


def best_rating(matches: list[Match]) -> OutletRating | None:
    """The match to use: one that can score, else whatever there is."""
    for match in matches:
        if match.rating.reliability_score is not None:
            return match.rating
    return matches[0].rating if matches else None


async def link_source(
    session: AsyncSession, source: Source, aliases: dict[str, str] | None = None
) -> OutletRating | None:
    """Work out and store a source's rating. Does not commit."""
    rating = best_rating(await ratings_for_source(session, source, aliases))
    # Both, so the relationship a page reads agrees with the column a query uses.
    source.rating = rating
    source.outlet_rating_id = rating.id if rating is not None else None
    return rating


@dataclass
class LinkResult:
    linked: int = 0
    unrated: int = 0
    changed: int = 0


async def link_unlinked(
    session: AsyncSession, aliases: dict[str, str] | None = None
) -> LinkResult:
    """Link the sources that have no rating yet but have articles waiting to be scored.

    Only those: a source nobody is waiting on can stay unresolved until its
    articles arrive, and this runs before every scoring batch.
    """
    waiting = select(Article.source_id).outerjoin(
        ArticleScore, ArticleScore.article_id == Article.id
    ).where(ArticleScore.id.is_(None), Article.duplicate_of_id.is_(None)).distinct()
    sources = await session.scalars(
        select(Source).where(Source.outlet_rating_id.is_(None), Source.id.in_(waiting))
    )
    result = LinkResult()
    for source in list(sources):
        if await link_source(session, source, aliases) is not None:
            result.linked += 1
            result.changed += 1
        else:
            result.unrated += 1
    await session.commit()
    return result


async def link_all(session: AsyncSession, aliases: dict[str, str] | None = None) -> LinkResult:
    """Re-resolve every outlet-like source, after an import or an alias change."""
    result = LinkResult()
    sources = await session.scalars(
        select(Source).where(Source.source_type.in_(OUTLET_SOURCE_TYPES))
    )
    for source in list(sources):
        before = source.outlet_rating_id
        rating = await link_source(session, source, aliases)
        if rating is not None:
            result.linked += 1
        else:
            result.unrated += 1
        if source.outlet_rating_id != before:
            result.changed += 1
    await session.commit()
    return result


async def _relink_same_name(session: AsyncSession, key: str) -> None:
    """Sources whose names normalise alike share a bridge, so all follow it."""
    for source in await session.scalars(select(Source)):
        if name_key(source.name) == key:
            await link_source(session, source)


async def bridge(session: AsyncSession, source: Source, rating: OutletRating) -> None:
    """Make ``source`` that rated outlet from now on. Does not commit."""
    key = name_key(source.name)
    if not key:
        raise RatingRejected("This source has no name to bridge.")
    row = await session.scalar(select(SourceBridge).where(SourceBridge.name_key == key))
    if row is None:
        session.add(SourceBridge(name_key=key, provider=rating.provider,
                                 provider_id=rating.provider_id))
    else:
        row.provider, row.provider_id = rating.provider, rating.provider_id
    await session.flush()
    await _relink_same_name(session, key)


async def unbridge(session: AsyncSession, source: Source) -> None:
    """Take a bridge away; the automatic rules decide again. Does not commit."""
    key = name_key(source.name)
    await session.execute(delete(SourceBridge).where(SourceBridge.name_key == key))
    await session.flush()
    await _relink_same_name(session, key)


def _label(raw: str | None, allowed: tuple[str, ...], what: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    by_key = {label_key(label): label for label in allowed}
    found = by_key.get(label_key(text))
    if found is None:
        raise RatingRejected(f"{what} must be one of: {', '.join(allowed)}.")
    return found


def _number(raw: str | float | None) -> float | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise RatingRejected("The number must be between 0 and 10.") from None
    if not math.isfinite(value) or not 0 <= value <= 10:
        raise RatingRejected("The number must be between 0 and 10 (0 is the most reliable).")
    return value


async def set_manual_rating(
    session: AsyncSession,
    source: Source,
    *,
    reliability: str | None,
    number: str | float | None,
    lean: str | None,
    now: datetime,
) -> OutletRating:
    """Store a rating typed in for ``source`` and bridge to it. Does not commit.

    Needs a factual label or MBFC's 0-10 number (0 best): a rating that cannot
    be scored would leave the outlet's articles unscored all the same. With only
    a number, the label is the band MBFC gives it.
    """
    label = _label(reliability, RELIABILITY_LABELS, "Factual reporting")
    value = _number(number)
    lean_label = _label(lean, LEAN_LABELS, "Political lean")
    if label is None and value is None:
        raise RatingRejected("Give a factual-reporting rating or MBFC's 0-10 number.")
    if label is None and value is not None:
        label = band_for(value).title()
    key = name_key(source.name)
    row = await session.scalar(
        select(OutletRating).where(
            OutletRating.provider == MANUAL, OutletRating.provider_id == key
        )
    )
    if row is None:
        row = OutletRating(provider=MANUAL, provider_id=key, retrieved_at=now,
                           outlet_name=source.name, name_key=key)
        session.add(row)
    row.outlet_name = source.name[:255]
    row.reliability = label
    row.raw_score = value
    row.reliability_score = mbfc_reliability_score(label, value)
    row.lean = lean_label
    row.lean_score = mbfc_lean_score(lean_label)
    row.retrieved_at = now
    await session.flush()
    await bridge(session, source, row)
    return row
