"""The "For you" feed: the week's articles ranked by how much they resemble
what the operator liked.

It learns from ratings, with no model generation per article. Each headline's
embedding (``Article.title_embedding``, unit vectors made for ``stories``) is
compared with three averages: what was liked, what was disliked, and the week's
news as a whole -- the background. Likes alone are enough: the score then says
"closer to what you like than to typical news", which is why the feed can start
before there is a single low rating (the operator mostly rated what they shared).
Dislikes pull similar articles down as they arrive.

An average is the right model while ratings are few and one-sided. Logistic
regression is the upgrade once they are in the hundreds and include dislikes;
``evaluate`` says how well this one does, so the switch is a measured one.

**The week is scored in PostgreSQL** (pgvector, ``hub.core.vector``): the background is the
pool's ``avg(title_embedding)``, and each article's score is three inner products in one
query, so the ~14,000 headlines of a week never leave the database. Only the rated articles
(a few hundred) and the best matches named in "Because you liked ..." are read into Python.
A headline embedded by another ``EMBED_MODEL`` (a different length) is left out, not failed on.
"""

from __future__ import annotations

import bisect
import logging
import math
import operator
import statistics
from array import array
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import Float, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.core.vector import Vector, from_text, same_size
from hub.curator.articles import FOR_YOU_POOL_DAYS, latest_rating_id
from hub.curator.collection import get_state, set_state
from hub.curator.config import CuratorSettings
from hub.curator.models import EMAIL_SOURCE, Article, ArticleRating, PublishedPost, Source
from hub.curator.stories import pack_vector, unpack_vector
from hub.curator.timeutils import utcnow

logger = logging.getLogger(__name__)

#: The feed covers what the Articles page shows by default.
POOL_DAYS = FOR_YOU_POOL_DAYS
#: Rated articles, with headline embeddings, before the feed appears (the
#: operator's number). At least one of them must be liked.
MIN_RATINGS = 20
#: A rating's pull halves every this many days: taste drifts.
HALF_LIFE_DAYS = 180
#: How much the disliked average pulls down, beside the liked one.
DISLIKE_PULL = 0.5
#: What each interest says. A 3 says nothing either way.
INTEREST_WEIGHT = {5: 1.0, 4: 0.6, 3: 0.0, 2: -0.6, 1: -1.0}
#: "Because you liked ..." is worked out for this many of the best matches: it
#: compares each with every liked article, too slow for the whole week.
EXPLAIN_TOP = 200
#: ...and only from this place up: below it the nearest like is only the least
#: unlike, and naming it would claim a resemblance that is not there.
EXPLAIN_FROM = 50.0
#: The evaluation holds out this share of the newest likes, and needs this many.
HOLDOUT_SHARE = 0.2
MIN_LIKED_FOR_REPORT = 5

STATUS_KEY = "for_you_status"


#: Enough of a summary to say what an issue is about, short enough to embed fast.
EMAIL_EMBED_CHARS = 1_500


@dataclass
class _Item:
    id: int
    title: str
    vector: array | None
    interest: int = 0
    rated_at: datetime | None = None
    #: The pool's: the best match it has had, and the liked story named then.
    best: float | None = None
    because: int | None = None
    #: What gets embedded, when it is not the headline alone: an email item's
    #: title is often vague, so its summary goes with it.
    text: str | None = None
    #: The pool's: whether it has an embedding (its vector stays in the database).
    embedded: bool = False


def embed_text(title: str, summary: str | None, is_email: bool) -> str | None:
    """The text to embed for an article, or None to embed the headline alone."""
    return f"{title}. {summary}"[:EMAIL_EMBED_CHARS] if is_email and summary else None


@dataclass
class Taste:
    liked: array | None
    disliked: array | None
    background: array | None
    liked_count: int = 0
    disliked_count: int = 0


@dataclass
class ForYouReport:
    #: "ready", "cold" (not enough ratings yet) or "empty" (nothing to rank).
    state: str = "ready"
    rated: int = 0
    liked: int = 0
    disliked: int = 0
    ranked: int = 0
    embedded: int = 0
    #: Ratings still needed before the feed appears.
    needed: int = 0
    #: Why some headlines have no embedding (Ollama down, model not pulled).
    note: str | None = None


@dataclass
class Accuracy:
    held_out: int = 0
    trained_on: int = 0
    pool: int = 0
    #: Where held-out likes would rank among this week's articles, 0-100: the
    #: median. 50 is chance; higher means it is learning.
    median: float | None = None
    rows: list[tuple[str, float]] = field(default_factory=list)
    note: str | None = None


# --- The arithmetic: plain functions over vectors, for tests --------------------


def _dot(a, b) -> float:
    return sum(map(operator.mul, a, b))


def centroid(weighted: list[tuple[array, float]]) -> array | None:
    """The weighted average direction, as a unit vector; None if there is none."""
    total = sum(weight for _, weight in weighted)
    if not weighted or total <= 0:
        return None
    acc = [0.0] * len(weighted[0][0])
    for vector, weight in weighted:
        for i, x in enumerate(vector):
            acc[i] += x * weight
    norm = math.sqrt(sum(x * x for x in acc))
    if norm == 0:
        return None
    return array("f", (x / norm for x in acc))


def recency(rated_at: datetime, now: datetime) -> float:
    age_days = max((now - rated_at).total_seconds(), 0) / 86_400
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def build_taste(rated: list[_Item], background: list[array], now: datetime) -> Taste:
    liked, disliked = [], []
    for item in rated:
        if item.vector is None:
            continue
        weight = INTEREST_WEIGHT.get(item.interest, 0.0) * recency(item.rated_at or now, now)
        if weight > 0:
            liked.append((item.vector, weight))
        elif weight < 0:
            disliked.append((item.vector, -weight))
    return Taste(
        liked=centroid(liked),
        disliked=centroid(disliked),
        background=centroid([(vector, 1.0) for vector in background]),
        liked_count=len(liked),
        disliked_count=len(disliked),
    )


def taste_score(vector, taste: Taste) -> float:
    score = _dot(vector, taste.liked)
    if taste.background is not None:
        score -= _dot(vector, taste.background)
    if taste.disliked is not None:
        score -= DISLIKE_PULL * _dot(vector, taste.disliked)
    return score


def percentiles(scores: list[float]) -> list[float]:
    """Each score's place among all of them, 0 (lowest) to 100 (highest).
    Equal scores share a place, so a tie never looks like a difference."""
    if not scores:
        return []
    if len(scores) == 1:
        return [100.0]
    ordered = sorted(scores)
    top = len(scores) - 1
    return [100.0 * bisect.bisect_left(ordered, score) / top for score in scores]


def _place(score: float, ordered_pool: list[float]) -> float:
    """Where a score would rank among the pool's, 0-100."""
    return 100.0 * bisect.bisect_left(ordered_pool, score) / max(len(ordered_pool), 1)


# --- Reading and writing ----------------------------------------------------


async def _rated(session: AsyncSession) -> list[_Item]:
    """Every rated article with its newest rating: that is the one that counts."""
    rows = (
        await session.execute(
            select(Article.id, Article.title, Article.title_embedding,
                   ArticleRating.interest, ArticleRating.created_at,
                   Article.summary, Source.source_type)
            .join(ArticleRating, ArticleRating.article_id == Article.id)
            .join(Source, Source.id == Article.source_id)
            .where(ArticleRating.id == latest_rating_id())
        )
    ).all()
    return [
        _Item(row.id, row.title, unpack_vector(row.title_embedding), row.interest, row.created_at,
              text=embed_text(row.title, row.summary, row.source_type == EMAIL_SOURCE))
        for row in rows
    ]


def _in_pool(now: datetime) -> list:
    """What the feed can offer: this week's originals not yet rated or posted."""
    rated = exists().where(ArticleRating.article_id == Article.id)
    posted = exists().where(PublishedPost.article_id == Article.id)
    return [
        Article.duplicate_of_id.is_(None),
        Article.fetched_at >= now - timedelta(days=POOL_DAYS),
        ~rated,
        ~posted,
    ]


async def _pool(session: AsyncSession, now: datetime) -> list[_Item]:
    """The pool's articles, without their vectors: those are compared in SQL."""
    rows = (
        await session.execute(
            select(Article.id, Article.title, Article.title_embedding.is_not(None).label("embedded"),
                   Article.for_you_best, Article.for_you_because,
                   Article.summary, Source.source_type)
            .join(Source, Source.id == Article.source_id)
            .where(*_in_pool(now))
        )
    ).all()
    return [
        _Item(row.id, row.title, None, best=row.for_you_best, because=row.for_you_because,
              text=embed_text(row.title, row.summary, row.source_type == EMAIL_SOURCE),
              embedded=bool(row.embedded))
        for row in rows
    ]


def _unit(vector) -> array | None:
    if vector is None:
        return None
    norm = math.sqrt(sum(x * x for x in vector))
    return array("f", (x / norm for x in vector)) if norm else None


async def _background(session: AsyncSession, now: datetime, size: int) -> array | None:
    """The week's news as a whole: the pool's average direction, worked out in SQL."""
    mean = await session.scalar(
        select(func.avg(Article.title_embedding, type_=Vector()))
        .where(*_in_pool(now), func.vector_dims(Article.title_embedding) == size)
    )
    return _unit(from_text(mean))


async def _pool_scores(session: AsyncSession, taste: Taste, now: datetime) -> list[tuple[int, float]]:
    """(id, ``taste_score``) for every pool article with an embedding, scored in SQL."""
    column = Article.title_embedding
    score = column.inner_product(taste.liked)
    if taste.background is not None:
        score = score - column.inner_product(taste.background)
    if taste.disliked is not None:
        score = score - DISLIKE_PULL * column.inner_product(taste.disliked)
    rows = await session.execute(
        select(Article.id, score.cast(Float)).where(*_in_pool(now), same_size(column, taste.liked))
    )
    return [(row[0], float(row[1])) for row in rows]


async def _because(session: AsyncSession, ids: list[int], liked: list[_Item]) -> dict[int, int]:
    """The liked article each of these best matches most resembles."""
    if not ids or not liked:
        return {}
    rows = await session.execute(select(Article.id, Article.title_embedding).where(Article.id.in_(ids)))
    because: dict[int, int] = {}
    for article_id, raw in rows:
        vector = from_text(raw)
        if vector is None:
            continue
        nearest = max((item for item in liked if len(item.vector) == len(vector)),
                      key=lambda item: _dot(vector, item.vector), default=None)
        if nearest is not None:
            because[article_id] = nearest.id
    return because


async def _rank(session: AsyncSession, rated: list[_Item], now: datetime):
    """The taste, every pool article's place, and the liked article each of the best
    matches most resembles."""
    liked = [item for item in rated if item.vector is not None and INTEREST_WEIGHT.get(item.interest, 0) > 0]
    size = len(liked[0].vector)
    rated = [item for item in rated if item.vector is not None and len(item.vector) == size]
    taste = build_taste(rated, [], now)
    taste.background = await _background(session, now, size)
    scores = await _pool_scores(session, taste, now)
    places = percentiles([score for _id, score in scores])
    best = sorted(range(len(scores)), key=places.__getitem__, reverse=True)[:EXPLAIN_TOP]
    shown = [scores[i][0] for i in best if places[i] >= EXPLAIN_FROM]
    because = await _because(session, shown, [i for i in liked if len(i.vector) == size])
    return taste, [(article_id, place) for (article_id, _s), place in zip(scores, places, strict=True)], because


async def _embed_missing(
    session: AsyncSession, client: httpx.AsyncClient, settings: CuratorSettings, items: list[_Item]
) -> int:
    """Embed the headlines that have none -- rated ones older than the
    ``stories`` window, mostly -- and store them. Raises ``EmbedUnavailable``."""
    # Imported here: crosstrends imports scoring, which imports stories.
    from hub.curator.crosstrends import EMBED_BATCH, embed_texts

    todo = [item for item in items if item.vector is None and not item.embedded]
    for start in range(0, len(todo), EMBED_BATCH):
        chunk = todo[start : start + EMBED_BATCH]
        vectors = await embed_texts(client, settings, [item.text or item.title for item in chunk])
        for item, vector in zip(chunk, vectors, strict=True):
            item.vector = array("f", vector)
            item.embedded = True
        await session.execute(
            update(Article),
            [{"id": item.id, "title_embedding": pack_vector(item.vector)} for item in chunk],
        )
        await session.commit()
    return len(todo)


def _readiness(rated: list[_Item]) -> int:
    """How many more ratings the feed needs: 0 when it can run."""
    usable = [item for item in rated if item.vector is not None]
    if not any(INTEREST_WEIGHT.get(item.interest, 0) > 0 for item in usable):
        return max(MIN_RATINGS - len(usable), 1)
    return max(MIN_RATINGS - len(usable), 0)


async def refresh(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    now: datetime | None = None,
) -> ForYouReport:
    """Re-rank the whole week, so every match shares one basis, and store it."""
    from hub.curator.crosstrends import EmbedUnavailable

    now = now or utcnow()
    rated = await _rated(session)
    pool = await _pool(session, now)
    report = ForYouReport()
    try:
        report.embedded = await _embed_missing(session, client, settings, [*rated, *pool])
    except EmbedUnavailable as exc:
        # Rank with the headlines already embedded: most of the week is, from
        # the stories stage.
        report.note = str(exc)
        await session.rollback()

    usable = [item for item in rated if item.vector is not None]
    ranked = {item.id: item for item in pool if item.embedded}
    report.rated = len(usable)
    report.liked = sum(1 for item in usable if INTEREST_WEIGHT.get(item.interest, 0) > 0)
    report.disliked = sum(1 for item in usable if INTEREST_WEIGHT.get(item.interest, 0) < 0)
    report.needed = _readiness(rated)

    # Last run's live matches go first: articles rated, posted or aged out since
    # are no longer in this week's feed. The best match and its "because" stay:
    # they keep an older story recommended (the prune and the Older view read them).
    await session.execute(update(Article).where(Article.for_you.is_not(None)).values(for_you=None))
    if report.needed:
        report.state = "cold"
    elif not ranked:
        report.state = "empty"
    else:
        _, places, because = await _rank(session, usable, now)
        if places:
            await session.execute(
                update(Article),
                # Only articles read as this run's pool: one gathered since is ranked next time.
                [_match_row(ranked[article_id], round(place, 1), because.get(article_id))
                 for article_id, place in places if article_id in ranked],
            )
        report.ranked = len(places)
    await set_state(session, STATUS_KEY, {**asdict(report), "at": now.isoformat()})
    await session.commit()
    return report


def _match_row(item: _Item, place: float, because: int | None) -> dict:
    """This run's match, and the best one kept: a best match only ever rises."""
    row = {"id": item.id, "for_you": place}
    if item.best is None or place >= item.best:
        row["for_you_best"] = place
        row["for_you_because"] = because or item.because
    return row


async def status(session: AsyncSession) -> dict:
    return await get_state(session, STATUS_KEY)


async def because_titles(session: AsyncSession, articles: list[Article]) -> dict[int, str]:
    """The liked headline each shown article most resembles, by shown article id."""
    wanted = {a.id: a.for_you_because for a in articles if a.for_you_because}
    if not wanted:
        return {}
    titles = dict((await session.execute(
        select(Article.id, Article.title).where(Article.id.in_(set(wanted.values())))
    )).all())
    return {shown: titles[liked] for shown, liked in wanted.items() if liked in titles}


async def evaluate(session: AsyncSession, *, now: datetime | None = None) -> Accuracy:
    """How well the feed would have found your newest likes, had it not seen them.

    Holds out the newest share of liked ratings, builds the taste from the rest,
    and ranks each held-out headline against this week's articles. Uses stored
    embeddings only, and writes nothing.
    """
    now = now or utcnow()
    rated = [item for item in await _rated(session) if item.vector is not None]
    pool = [item for item in await _pool(session, now) if item.embedded]
    liked = sorted(
        (item for item in rated if INTEREST_WEIGHT.get(item.interest, 0) > 0),
        key=lambda item: item.rated_at or now,
    )
    report = Accuracy(pool=len(pool))
    if len(liked) < MIN_LIKED_FOR_REPORT:
        report.note = (f"Needs {MIN_LIKED_FOR_REPORT} liked ratings with embeddings; there are "
                       f"{len(liked)}. Run `python -m hub.curator foryou` first to embed older ones.")
        return report
    if not pool:
        report.note = "No articles from this week have embeddings to rank against."
        return report
    count = max(1, round(len(liked) * HOLDOUT_SHARE))
    held = liked[-count:]
    held_ids = {item.id for item in held}
    train = [item for item in rated if item.id not in held_ids]

    size = len(held[0].vector)
    taste = build_taste([item for item in train if len(item.vector) == size], [], now)
    taste.background = await _background(session, now, size)
    if taste.liked is None:
        report.note = "The liked ratings left after holding some out have no embeddings."
        return report
    ordered = sorted(score for _id, score in await _pool_scores(session, taste, now))
    report.rows = [(item.title, _place(taste_score(item.vector, taste), ordered))
                   for item in held if len(item.vector) == size]
    report.held_out = len(held)
    report.trained_on = len(train)
    report.median = statistics.median(place for _, place in report.rows)
    return report
