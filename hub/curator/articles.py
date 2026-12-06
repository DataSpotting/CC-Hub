"""What the rating page reads and writes."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from hub.curator.housekeeping import FOR_YOU_KEEP_FROM
from hub.curator.models import (
    EMAIL_SOURCE,
    RATING_REASONS,
    Article,
    ArticleRating,
    ArticleScore,
    OutletRating,
    PublishedPost,
    Source,
)
from hub.curator.ratings.normalise import BAND_SCORE_RANGES
from hub.curator.scoring import SHELF_LASTING
from hub.curator.timeutils import utcnow

PAGE_SIZE = 50
MAX_FEEDBACK = 4_000
#: "For you" ranks this many days live; older recommendations keep their best match.
FOR_YOU_POOL_DAYS = 7
#: The For you page's views: this week, kept older ones, lasting ones of any age.
FOR_YOU_VIEWS = ("recent", "older", "timeless")


@dataclass
class ArticleFilters:
    topic_id: int | None = None
    min_score: float | None = None
    #: "yes", "no", "noreasons" (rated, newest rating has no reasons) or None for either.
    rated: str | None = None
    #: "yes", "no" or None for either.
    scored: str | None = None
    #: Only articles fetched within this many days.
    days: int | None = 7
    show_duplicates: bool = False
    #: A factual band from ``BAND_SCORE_RANGES``, "unrated", or None for any.
    mbfc: str | None = None
    #: Words that must all appear (any order) in the title, summary or outlet;
    #: "a phrase" must appear as written and -word must not appear.
    q: str | None = None
    #: A news agency: an outlet's name or the name it is credited as.
    agency: str | None = None
    #: One story's copies: the article and every article folded into it.
    copies_of: int | None = None
    #: The "For you" feed, as one of ``FOR_YOU_VIEWS``; None for the Articles page.
    for_you: str | None = None
    #: The Email view: only newsletters from the operator's mailbox. Everywhere
    #: else they are left out, except in For you, where they rank with the rest.
    email: bool = False
    #: In For you: only the newsletters from the operator's mailbox.
    for_you_email: bool = False
    #: The Break the bubble view (``curator.bubble``); it has no filters of its own.
    bubble: bool = False
    page: int = 1


_QUERY_TERM = re.compile(r'(-?)"([^"]+)"|(-?)(\S+)')


def parse_search(raw: str | None) -> tuple[list[str], list[str]]:
    """``(required, excluded)`` from ``fed "rate cut" -crypto``.

    Quotes keep a phrase together; a leading minus excludes. A bare "-" is a
    word like any other, and nothing here is passed to the database as a pattern.
    """
    required: list[str] = []
    excluded: list[str] = []
    for quoted_minus, phrase, minus, word in _QUERY_TERM.findall(raw or ""):
        text = (phrase or word).strip()
        if not text or text == "-":
            continue
        (excluded if (quoted_minus or minus) else required).append(text)
    return required[:12], excluded[:12]


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _mentions(term: str):
    pattern = _like(term)
    return or_(
        Article.title.ilike(pattern, escape="\\"),
        # Coalesced: NOT (NULL OR ...) is NULL, which would drop every article
        # without a summary from an exclusion instead of keeping it.
        func.coalesce(Article.summary, "").ilike(pattern, escape="\\"),
        Source.name.ilike(pattern, escape="\\"),
        func.coalesce(Source.attribution, "").ilike(pattern, escape="\\"),
    )


async def _agency_ids(session: AsyncSession, agency: str) -> list[int]:
    """Sources an agency name stands for: an exact name or credit if there is
    one ("AP" must not also pull in "Appalachian News"), else a partial match."""
    name = agency.strip().lower()
    exact = (
        await session.scalars(
            select(Source.id).where(
                or_(func.lower(Source.name) == name, func.lower(Source.attribution) == name)
            )
        )
    ).all()
    if exact:
        return list(exact)
    pattern = _like(name)
    return list(
        (
            await session.scalars(
                select(Source.id).where(
                    or_(
                        Source.name.ilike(pattern, escape="\\"),
                        Source.attribution.ilike(pattern, escape="\\"),
                    )
                )
            )
        ).all()
    )


async def agencies(session: AsyncSession, *, limit: int = 400) -> list[tuple[str, int]]:
    """Outlets that have articles stored, busiest first, with their counts."""
    rows = await session.execute(
        select(Source.name, func.count(Article.id))
        .join(Article, Article.source_id == Source.id)
        .where(Article.duplicate_of_id.is_(None))
        .group_by(Source.id)
        .order_by(func.count(Article.id).desc(), Source.name)
        .limit(limit)
    )
    return [(name, int(count)) for name, count in rows.all()]


async def list_articles(
    session: AsyncSession, filters: ArticleFilters, *, now: datetime | None = None
) -> tuple[list[Article], int]:
    """A page of articles, best score first, and the total that match."""
    now = now or utcnow()
    query = (
        select(Article)
        .join(Source, Source.id == Article.source_id)
        .outerjoin(ArticleScore, ArticleScore.article_id == Article.id)
    )
    has_rating = exists().where(ArticleRating.article_id == Article.id)

    if filters.email:
        query = query.where(Source.source_type == EMAIL_SOURCE)
    elif not filters.for_you:
        # The Articles list is the web's: email has its own view.
        query = query.where(Source.source_type != EMAIL_SOURCE)

    if filters.for_you:
        # Rated or posted since the last ranking: already seen, so out of the feed.
        posted = exists().where(PublishedPost.article_id == Article.id)
        query = query.where(~has_rating, ~posted)
        if filters.for_you_email:
            query = query.where(Source.source_type == EMAIL_SOURCE)
        if filters.for_you == "recent":
            query = query.where(Article.for_you.is_not(None))
        else:
            # Recommended once, by the measure the prune keeps them on.
            query = query.where(Article.for_you_best >= FOR_YOU_KEEP_FROM)
        if filters.for_you == "older":
            query = query.where(Article.fetched_at < now - timedelta(days=FOR_YOU_POOL_DAYS))
        elif filters.for_you == "timeless":
            # The list already joins the score: a sub-query on it would correlate away.
            query = query.where(ArticleScore.shelf_life == SHELF_LASTING)
    if filters.copies_of is not None:
        query = query.where(or_(Article.id == filters.copies_of, Article.duplicate_of_id == filters.copies_of))
    elif not filters.show_duplicates:
        query = query.where(Article.duplicate_of_id.is_(None))
    if filters.topic_id is not None:
        query = query.where(Article.topic_id == filters.topic_id)
    if filters.min_score is not None:
        query = query.where(ArticleScore.combined_score >= filters.min_score)
    if filters.rated == "yes":
        query = query.where(has_rating)
    elif filters.rated == "no":
        query = query.where(~has_rating)
    elif filters.rated == "noreasons":
        query = query.where(lacks_reasons())
    if filters.scored == "yes":
        query = query.where(ArticleScore.id.is_not(None))
    elif filters.scored == "no":
        query = query.where(ArticleScore.id.is_(None))
    if filters.days:
        query = query.where(Article.fetched_at >= now - timedelta(days=filters.days))
    required, excluded = parse_search(filters.q)
    for term in required:
        query = query.where(_mentions(term))
    for term in excluded:
        query = query.where(~_mentions(term))
    if (filters.agency or "").strip():
        query = query.where(Source.id.in_(await _agency_ids(session, filters.agency) or [0]))
    if filters.mbfc:
        query = query.outerjoin(OutletRating, OutletRating.id == Source.outlet_rating_id)
        if filters.mbfc == "unrated":
            query = query.where(OutletRating.reliability_score.is_(None))
        elif filters.mbfc in BAND_SCORE_RANGES:
            low, high = BAND_SCORE_RANGES[filters.mbfc]
            query = query.where(
                OutletRating.reliability_score > low, OutletRating.reliability_score <= high
            )

    total = await session.scalar(select(func.count()).select_from(query.subquery()))

    page = max(filters.page, 1)
    order = (
        (Article.for_you.desc().nulls_last(),)
        if filters.for_you == "recent"
        else (Article.for_you_best.desc().nulls_last(),)
        if filters.for_you
        # Unscored last, then best first.
        else (ArticleScore.combined_score.is_(None), ArticleScore.combined_score.desc())
    )
    rows = await session.scalars(
        # Ties to the newest. NULLs last, explicitly: SQLite put them last in a
        # descending sort, PostgreSQL puts them first.
        query.order_by(*order, Article.published_at.desc().nulls_last(), Article.id.desc())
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


def reasons_from(raw) -> list[str]:
    """The picked reasons, checked against RATING_REASONS. Order kept, repeats dropped."""
    picked: list[str] = []
    for reason in raw or []:
        reason = str(reason).strip()
        if reason not in RATING_REASONS:
            raise RatingRejected(f"Unknown reason: {reason!r}.")
        if reason not in picked:
            picked.append(reason)
    return picked


def latest_rating_id():
    """An article's newest rating, picked as ``Article.latest_rating`` picks it."""
    newer = aliased(ArticleRating)
    return (
        select(newer.id)
        .where(newer.article_id == Article.id)
        .order_by(newer.created_at.desc(), newer.id.desc())
        .limit(1)
        .correlate(Article)
        .scalar_subquery()
    )


def lacks_reasons():
    """Rated, and the newest rating has no reasons: the clean-up list."""
    return exists().where(ArticleRating.id == latest_rating_id(), ArticleRating.reasons.is_(None))


def _same_note(a: str | None, b: str | None) -> bool:
    # A browser sends a textarea back with \r\n, whatever the stored note used.
    def norm(text):
        return (text or "").replace("\r\n", "\n").strip()[:MAX_FEEDBACK]
    return norm(a) == norm(b)


async def set_reasons(
    session: AsyncSession,
    article_id: int,
    reasons,
    *,
    interest=None,
    factuality=None,
    feedback: str | None = None,
) -> ArticleRating:
    """Change the reasons on an article's newest rating, in place, for clean-up.

    Unlike ``rate_article`` this adds no row: the rating keeps its interest,
    note and date. A new row dated today would make an old judgement look new
    to anything that weights recent ratings. The form's other fields are passed
    only to refuse a changed one rather than drop it unseen.
    """
    picked = reasons_from(reasons)
    rating = await session.scalar(
        select(ArticleRating)
        .where(ArticleRating.article_id == article_id)
        .order_by(ArticleRating.created_at.desc(), ArticleRating.id.desc())
        .limit(1)
    )
    if rating is None:
        raise RatingRejected("This story has no rating yet: use Save rating.")
    changed = []
    if interest not in (None, "") and _one_to_five(interest, "Interest") != rating.interest:
        changed.append("interest")
    if factuality not in (None, "") and _one_to_five(factuality, "Factuality") != rating.factuality:
        changed.append("factuality")
    if feedback is not None and not _same_note(feedback, rating.feedback_text):
        changed.append("note")
    if changed:
        raise RatingRejected(
            f"You changed the {' and '.join(changed)}: use Save rating to record that. "
            "Update reasons only changes nothing but the reasons."
        )
    rating.reasons = picked or None
    await session.commit()
    return rating


async def rate_article(
    session: AsyncSession,
    article_id: int,
    interest,
    factuality,
    feedback: str | None,
    *,
    reasons=None,
    now: datetime | None = None,
    commit: bool = True,
) -> ArticleRating:
    """Record a rating. Rating again adds a row: the history is training data.

    The page shows the newest one; ``Article.latest_rating`` is that.
    ``commit=False`` leaves it to the caller, for a form that saves other
    things in the same go (the draft form).
    """
    interest_value = _one_to_five(interest, "Interest")
    factuality_value = _one_to_five(factuality, "Factuality")
    reason_values = reasons_from(reasons)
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
        reasons=reason_values or None,
        model_version=model_version,
        created_at=now or utcnow(),
    )
    session.add(rating)
    if commit:
        await session.commit()
    return rating


async def counts(session: AsyncSession) -> dict[str, int]:
    articles = await session.scalar(
        select(func.count(Article.id))
        .join(Source, Source.id == Article.source_id)
        .where(Article.duplicate_of_id.is_(None), Source.source_type != EMAIL_SOURCE)
    )
    email = await session.scalar(
        select(func.count(Article.id))
        .join(Source, Source.id == Article.source_id)
        .where(Source.source_type == EMAIL_SOURCE)
    )
    scored = await session.scalar(select(func.count(ArticleScore.id)))
    rated = await session.scalar(select(func.count(func.distinct(ArticleRating.article_id))))
    no_reasons = await session.scalar(select(func.count(Article.id)).where(lacks_reasons()))
    return {"articles": articles or 0, "scored": scored or 0, "rated": rated or 0,
            "no_reasons": no_reasons or 0, "email": email or 0}
