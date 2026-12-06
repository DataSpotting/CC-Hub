"""The same topic on more than one board: what is trending widely.

Each board's list means something only next to itself, so ``trends`` keeps them
apart. This finds the topics that appear on two or more of them -- a story on
Bluesky, Mastodon and Google News at once is bigger than one on a single
board -- and stores each as a ``TrendCluster``.

Items are embedded locally (Ollama, ``EMBED_MODEL``) and linked across boards
when close enough; the chat model then names each group and says which members
are not really about it, because vectors that are merely near are not always the
same story. Without Ollama (or without the embedding model) it falls back to
shared significant words, and says so.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import operator
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy import Float, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from hub.curator import trends as trend_service
from hub.curator.collectors.base import USER_AGENT
from hub.curator.config import CuratorSettings
from hub.curator.models import Trend, TrendCluster
from hub.curator.scoring import (
    OllamaClient,
    OllamaError,
    OllamaUnavailable,
    ollama_timeout,
)
from hub.curator.timeutils import utcnow
from hub.curator.words import tokens

logger = logging.getLogger(__name__)

EMBED_BATCH = 48
#: Groups named and checked by the chat model per run (the widest first).
MAX_CHECKED = 40
MAX_LABEL = 80


class EmbedUnavailable(Exception):
    """No embeddings this run: Ollama is off or does not have the model."""


@dataclass
class CrossReport:
    clusters: int = 0
    #: "embedding" or "words".
    method: str = "embedding"
    note: str | None = None


def platform_of(board_key: str) -> str:
    return board_key.split("-")[0]


# --- Embedding ---------------------------------------------------------------


async def embed_texts(
    client: httpx.AsyncClient, settings: CuratorSettings, texts: list[str]
) -> list[list[float]]:
    url = f"{settings.ollama_url}/api/embed"
    try:
        response = await client.post(
            url,
            json={"model": settings.embed_model, "input": texts},
            headers={"User-Agent": USER_AGENT},
            timeout=ollama_timeout(settings),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise EmbedUnavailable(f"Could not reach Ollama at {url}. Is it running?") from exc
    except httpx.HTTPError as exc:
        raise EmbedUnavailable(f"{exc.__class__.__name__}: {exc}") from exc
    if response.status_code == 404:
        raise EmbedUnavailable(
            f"Ollama does not have the embedding model {settings.embed_model!r}. "
            f"Run: ollama pull {settings.embed_model}"
        )
    if response.status_code >= 400:
        raise EmbedUnavailable(f"Ollama answered HTTP {response.status_code}: {response.text[:200]}")
    try:
        vectors = response.json()["embeddings"]
    except (ValueError, KeyError, TypeError) as exc:
        raise EmbedUnavailable("Ollama's embedding answer had no embeddings.") from exc
    if len(vectors) != len(texts) or not all(isinstance(v, list) and v for v in vectors):
        raise EmbedUnavailable("Ollama returned the wrong number of embeddings.")
    return [_unit(v) for v in vectors]


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


def _text(item: Trend) -> str:
    return item.name


# --- Grouping ----------------------------------------------------------------


def _group(count: int, linked) -> list[list[int]]:
    """Connected groups of indexes, given a ``linked(i, j)`` test."""
    parent = list(range(count))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(count):
        for j in range(i + 1, count):
            if linked(i, j):
                parent[find(i)] = find(j)
    groups: dict[int, list[int]] = {}
    for i in range(count):
        groups.setdefault(find(i), []).append(i)
    return [g for g in groups.values() if len(g) > 1]


def group_by_vectors(items: list[Trend], vectors: list[list[float]], threshold: float) -> list[list[int]]:
    """Items on different boards whose vectors are at least ``threshold`` alike.
    Two items of one board are never joined to each other directly."""
    return _group_vectors([i.source for i in items], vectors, threshold)


def _group_vectors(boards: list[str], vectors: list[list[float]], threshold: float) -> list[list[int]]:
    # Plain lists only: this runs in a worker thread (see ``build_clusters``).
    def linked(i: int, j: int) -> bool:
        if boards[i] == boards[j]:
            return False
        return sum(map(operator.mul, vectors[i], vectors[j])) >= threshold

    return _group(len(boards), linked)


async def linked_in_sql(session: AsyncSession, items: list[Trend], threshold: float) -> list[list[int]]:
    """``group_by_vectors`` with the comparing done by PostgreSQL (pgvector): every pair of
    stored items on different boards whose embeddings are at least ``threshold`` alike, in
    one self-join, then the same grouping. Vectors of another length (another
    ``EMBED_MODEL``) are never linked."""
    index = {item.id: n for n, item in enumerate(items)}
    a, b = aliased(Trend), aliased(Trend)
    rows = await session.execute(
        select(a.id, b.id).join(b, a.id < b.id).where(
            a.id.in_(index), b.id.in_(index), a.source != b.source,
            func.vector_dims(a.embedding) == func.vector_dims(b.embedding),
            a.embedding.op("<#>", return_type=Float)(b.embedding) <= -threshold,
        )
    )
    pairs = {(index[x], index[y]) for x, y in rows}
    return _group(len(items), lambda i, j: (i, j) in pairs)


def group_by_words(items: list[Trend]) -> list[list[int]]:
    """The fallback: two significant words in common (or one long one that is
    the whole of a short name), the rule ``scoring.trend_boost_for`` uses."""
    return _group_words([i.source for i in items], [tokens(i.name.lstrip("#")) for i in items])


def _group_words(boards: list[str], words: list[set[str]]) -> list[list[int]]:
    def linked(i: int, j: int) -> bool:
        if boards[i] == boards[j]:
            return False
        shared = words[i] & words[j]
        if len(shared) >= 2:
            return True
        return bool(shared) and len(shared) == min(len(words[i]), len(words[j])) and len(next(iter(shared))) >= 5

    return _group(len(boards), linked)


# --- Naming and checking -----------------------------------------------------

_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string"},
        "unrelated": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["topic", "unrelated"],
}


def _shortest(members: list[Trend]) -> str:
    return min((m.name.lstrip("#") for m in members), key=lambda n: (len(n.split()), len(n)))[:MAX_LABEL]


async def name_group(
    ollama: OllamaClient, members: list[Trend]
) -> tuple[str, set[int]]:
    """A short name for the topic and the numbers of members not about it.

    Never fatal: on any trouble the shortest member name stands in and nothing is
    dropped, which is what the embeddings alone said.
    """
    lines = "\n".join(f"{n}. [{platform_of(m.source)}] {m.name}" for n, m in enumerate(members))
    messages = [
        {"role": "system", "content": (
            "You compare items from different trending lists. Say what single topic or story "
            "most of them are about, in at most 6 words, as a news editor would name it. "
            "List the numbers of any items that are NOT about that topic. Answer JSON only.")},
        {"role": "user", "content": lines},
    ]
    try:
        raw = await ollama.chat(messages, _SCHEMA)
        data = json.loads(raw)
        topic = str(data.get("topic") or "").strip()[:MAX_LABEL]
        unrelated = {int(n) for n in data.get("unrelated") or [] if 0 <= int(n) < len(members)}
    except (OllamaError, OllamaUnavailable, ValueError, TypeError, AttributeError) as exc:
        logger.info("Could not name a trend group: %s", exc)
        return _shortest(members), set()
    return topic or _shortest(members), unrelated


# --- The run -----------------------------------------------------------------


def _rank(members: list[Trend]) -> float:
    boards = {m.source for m in members}
    platforms = {platform_of(b) for b in boards}
    best = min((m.rank or 99 for m in members), default=99)
    return len(platforms) * 1000 + len(boards) * 100 + max(0, 50 - best)


async def build_clusters(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    now: datetime | None = None,
    use_ollama: bool = True,
) -> CrossReport:
    """Find the topics on two or more boards in the newest batches and store them.

    ``use_ollama=False`` (outside the scoring window, when the PC that runs
    Ollama may be off) matches by shared words and names each group after its
    shortest member, asking Ollama nothing.
    """
    now = now or utcnow()
    report = CrossReport()
    boards = await trend_service.boards(session, lens="all", per_board=100, now=now)
    items = [item for board in boards for item in board.items]
    if len(items) < 2:
        return report
    boards_of = [i.source for i in items]

    try:
        if not use_ollama:
            raise EmbedUnavailable("outside the scoring window, Ollama is not asked.")
        todo = [i for i in items if not i.embedding]
        for start in range(0, len(todo), EMBED_BATCH):
            chunk = todo[start : start + EMBED_BATCH]
            for item, vector in zip(chunk, await embed_texts(client, settings, [_text(i) for i in chunk]), strict=True):
                item.embedding = vector
            await session.commit()
        # Every pair of items is compared -- hundreds of thousands of inner products --
        # by PostgreSQL, not in Python.
        groups = await linked_in_sql(session, items, settings.cross_match_threshold)
    except EmbedUnavailable as exc:
        report.method = "words"
        report.note = f"Matched by shared words only: {exc}"
        logger.log(logging.WARNING if use_ollama else logging.INFO, "%s", report.note)
        groups = await asyncio.to_thread(
            _group_words, boards_of, [tokens(i.name.lstrip("#")) for i in items]
        )

    ollama = OllamaClient(client, settings)
    candidates = sorted(([items[i] for i in g] for g in groups), key=_rank, reverse=True)
    stored = 0
    for position, members in enumerate(candidates):
        if len({m.source for m in members}) < 2:
            continue
        label = _shortest(members)
        if use_ollama and position < MAX_CHECKED:
            label, unrelated = await name_group(ollama, members)
            members = [m for n, m in enumerate(members) if n not in unrelated]
            if len({m.source for m in members}) < 2:
                continue
        boards_in = sorted({m.source for m in members})
        session.add(
            TrendCluster(
                detected_at=now, label=label, boards=boards_in,
                platforms=len({platform_of(b) for b in boards_in}),
                members=[m.id for m in members], score=_rank(members), method=report.method,
            )
        )
        stored += 1
    report.clusters = stored
    await session.commit()
    return report
