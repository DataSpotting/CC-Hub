"""One story, many outlets: fold the copies into the best-rated one.

The duplicate check at ingest (``ingest.title_hash``) only catches the same
headline twice. Outlets word one story differently -- "Fed holds rates steady"
and "Federal Reserve keeps rates unchanged" -- so each copy used to be stored,
scored by Ollama and offered for drafting. This compares recent headlines by
meaning (the embedding model the trends already use) and marks every copy but
one as a duplicate of it, through the same ``duplicate_of_id`` an exact
duplicate gets: so a folded copy is not scored, not drafted, hidden from the
Articles page unless asked for, and pruned like any other.

The copy kept is the one from the best-rated outlet: its 40 reliability points
make it the fairest score, a story first seen from an unrated outlet still gets
scored, and the post credits the more reliable source. An article the operator
rated or that has a post is never folded -- that is their decision on record.

Grouping is greedy, leader-first rather than "linked to anything linked": two
headlines each like a third need not be like each other, and chaining them
would merge distinct stories that share a name.
"""

from __future__ import annotations

import asyncio
import logging
import operator
from array import array
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.core.vector import from_text
from hub.curator.config import CuratorSettings
from hub.curator.models import (
    EMAIL_SOURCE,
    Article,
    ArticleRating,
    ArticleScore,
    OutletRating,
    PublishedPost,
    Source,
)
from hub.curator.timeutils import utcnow
from hub.curator.words import tokens

logger = logging.getLogger(__name__)

#: How far back to look for the same story: the exact-duplicate window too.
DEFAULT_DAYS = 3
#: Without the embedding model, headlines must share this many significant
#: words and this much of their vocabulary. Strict on purpose: a wrong fold
#: hides a story, a missed one only costs a second score -- and "Texas House
#: passes school voucher bill" is not "...school funding bill" (5 of 7 words).
WORDS_SHARED = 4
WORDS_JACCARD = 0.75
#: A word in more than this share of the window's headlines ("trump", "says")
#: does not make two headlines candidates on its own; comparing every pair that
#: shares one would be most of the window.
COMMON_WORD_SHARE = 0.02
COMMON_WORD_FLOOR = 20
CHUNK = 500
SAMPLE_GROUPS = 40


@dataclass
class Copy:
    title: str
    outlet: str
    #: Cosine similarity to the kept headline (Jaccard when matched by words).
    similarity: float


@dataclass
class Group:
    kept: Copy
    folded: list[Copy] = field(default_factory=list)


@dataclass
class StoryReport:
    folded: int = 0
    groups: int = 0
    #: "embedding", or "words" when Ollama could not embed.
    method: str = "embedding"
    note: str | None = None
    #: The biggest groups, for the dry run.
    sample: list[Group] = field(default_factory=list)


@dataclass
class _Item:
    id: int
    title: str
    outlet: str
    reliability: float | None
    scored: bool
    protected: bool
    fetched_at: datetime
    words: set[str]
    vector: array | None


def pack_vector(vector) -> array:
    """A vector as the ``title_embedding`` column takes it (pgvector, ``hub.core.vector``)."""
    return array("f", vector)


def unpack_vector(value) -> array | None:
    """The column's value as ``array('f')``; None for no embedding."""
    return from_text(value) if value is not None and len(value) else None


async def _window(session: AsyncSession, since: datetime) -> list[_Item]:
    """Every original fetched since ``since``, with what deciding needs."""
    scored = exists().where(ArticleScore.article_id == Article.id)
    rated = exists().where(ArticleRating.article_id == Article.id)
    posted = exists().where(PublishedPost.article_id == Article.id)
    rows = (
        await session.execute(
            select(
                Article.id, Article.title, Article.fetched_at, Article.title_embedding,
                Source.name, OutletRating.reliability_score,
                scored.label("scored"), (rated | posted).label("protected"),
            )
            .join(Source, Source.id == Article.source_id)
            .outerjoin(OutletRating, OutletRating.id == Source.outlet_rating_id)
            # An email item is never folded into a web story (nor the reverse), and
            # its embedding is made from title and summary by ``foryou``.
            .where(Article.duplicate_of_id.is_(None), Article.fetched_at >= since,
                   Source.source_type != EMAIL_SOURCE)
        )
    ).all()
    return [
        _Item(
            id=row.id, title=row.title, outlet=row.name, reliability=row.reliability_score,
            scored=bool(row.scored), protected=bool(row.protected), fetched_at=row.fetched_at,
            words=tokens(row.title), vector=unpack_vector(row.title_embedding),
        )
        for row in rows
    ]


async def _embed_missing(
    session: AsyncSession, client: httpx.AsyncClient, settings: CuratorSettings,
    items: list[_Item], *, dry_run: bool,
) -> None:
    """Give every item a vector, storing new ones. Raises ``EmbedUnavailable``."""
    # Imported here: crosstrends imports scoring, which calls this module.
    from hub.curator.crosstrends import EMBED_BATCH, embed_texts

    todo = [item for item in items if item.vector is None]
    for start in range(0, len(todo), EMBED_BATCH):
        chunk = todo[start : start + EMBED_BATCH]
        vectors = await embed_texts(client, settings, [item.title for item in chunk])
        for item, vector in zip(chunk, vectors, strict=True):
            item.vector = array("f", vector)
        if not dry_run:
            await session.execute(
                update(Article),
                [{"id": item.id, "title_embedding": pack_vector(item.vector)} for item in chunk],
            )
            await session.commit()


def _preference(item: _Item):
    """Which copy of a story to keep: the operator's own first, then the
    best-rated outlet, then one already scored, then the first seen."""
    return (
        not item.protected,
        -(item.reliability if item.reliability is not None else -1.0),
        not item.scored,
        item.fetched_at,
        item.id,
    )


def _match(a: _Item, b: _Item, threshold: float, by_words: bool) -> float | None:
    """How alike two headlines are, if they are the same story; else None."""
    if by_words or a.vector is None or b.vector is None:
        shared = len(a.words & b.words)
        jaccard = shared / (len(a.words | b.words) or 1)
        return jaccard if shared >= WORDS_SHARED and jaccard >= WORDS_JACCARD else None
    cosine = sum(map(operator.mul, a.vector, b.vector))
    return cosine if cosine >= threshold else None


def group_items(items: list[_Item], threshold: float, *, by_words: bool) -> list[tuple[_Item, list[tuple[_Item, float]]]]:
    """Leaders and the copies that fold into each. Pure, so it can run in a thread."""
    counts = Counter(word for item in items for word in item.words)
    common = max(COMMON_WORD_FLOOR, int(len(items) * COMMON_WORD_SHARE))

    def keys(item: _Item) -> set[str]:
        rare = {w for w in item.words if counts[w] <= common}
        return rare or item.words

    leaders: list[tuple[_Item, list[tuple[_Item, float]]]] = []
    by_word: dict[str, list[int]] = {}
    for item in sorted(items, key=_preference):
        match = None
        if not item.protected:
            candidates = sorted({i for w in keys(item) for i in by_word.get(w, ())})
            for index in candidates:
                similarity = _match(item, leaders[index][0], threshold, by_words)
                if similarity is not None:
                    match = (index, similarity)
                    break
        if match is not None:
            leaders[match[0]][1].append((item, match[1]))
            continue
        leaders.append((item, []))
        for word in keys(item):
            by_word.setdefault(word, []).append(len(leaders) - 1)
    return [(leader, copies) for leader, copies in leaders if copies]


async def fold_same_stories(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    now: datetime | None = None,
    days: int = DEFAULT_DAYS,
    dry_run: bool = False,
) -> StoryReport:
    """Fold the copies of each recent story into the best-rated one. Commits."""
    from hub.curator.crosstrends import EmbedUnavailable

    now = now or utcnow()
    report = StoryReport()
    items = await _window(session, now - timedelta(days=days))
    if len(items) < 2:
        return report
    try:
        await _embed_missing(session, client, settings, items, dry_run=dry_run)
    except EmbedUnavailable as exc:
        report.method = "words"
        report.note = f"Matched by shared words only: {exc}"
        logger.warning("%s", report.note)

    groups = await asyncio.to_thread(
        group_items, items, settings.story_match_threshold, by_words=report.method == "words"
    )
    report.groups = len(groups)
    report.folded = sum(len(copies) for _leader, copies in groups)
    report.sample = [
        Group(Copy(leader.title, leader.outlet, 1.0),
              [Copy(c.title, c.outlet, round(s, 3)) for c, s in copies])
        for leader, copies in sorted(groups, key=lambda g: -len(g[1]))[:SAMPLE_GROUPS]
    ]
    if dry_run or not groups:
        return report

    for leader, copies in groups:
        ids = [copy.id for copy, _s in copies]
        for start in range(0, len(ids), CHUNK):
            chunk = ids[start : start + CHUNK]
            # Their own exact duplicates first, so every chain stays one deep.
            await session.execute(
                update(Article).where(Article.duplicate_of_id.in_(chunk)).values(duplicate_of_id=leader.id)
            )
            await session.execute(
                update(Article).where(Article.id.in_(chunk)).values(duplicate_of_id=leader.id)
            )
    await session.commit()
    logger.info("Folded %d same-story articles into %d stories (%s).", report.folded, report.groups, report.method)
    return report


async def also_reported_by(session: AsyncSession, article_ids: list[int]) -> dict[int, list[str]]:
    """The other outlets carrying each of these stories, for the Articles page."""
    if not article_ids:
        return {}
    rows = (
        await session.execute(
            select(Article.duplicate_of_id, Source.name)
            .join(Source, Source.id == Article.source_id)
            .where(Article.duplicate_of_id.in_(article_ids))
            .order_by(Article.fetched_at)
        )
    ).all()
    found: dict[int, list[str]] = {}
    # Outlets whose copies were pruned first: they were seen first.
    for article_id, noted in (await session.execute(
        select(Article.id, Article.also_reported)
        .where(Article.id.in_(article_ids), Article.also_reported.is_not(None))
    )).all():
        found[article_id] = list(noted)
    for original, name in rows:
        names = found.setdefault(original, [])
        if name not in names:
            names.append(name)
    return found
