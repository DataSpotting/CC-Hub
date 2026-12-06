"""Re-file stored articles under the topics as they are now.

A topic is only ever chosen while scoring, so a topic added later (Health) has
nothing in it until new articles are scored, and older ones stay filed under
whatever fitted then. This is a topic-only pass: it asks the model for one
word per article and changes ``topic_id`` and ``category`` and nothing else --
never a score, a rating, or an article that has a post (its post already
carries the hashtags of the topic it had).

It writes nothing unless asked (``apply``), so a run can be read first. A reply
that is not one of the topics is left as it was, never guessed at.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.models import Article, PublishedPost, Topic
from hub.curator.scoring import (
    MAX_ARTICLE_CHARS,
    NO_TOPIC,
    OllamaClient,
    OllamaError,
    OllamaUnavailable,
)
from hub.curator.timeutils import utcnow

COMMIT_EVERY = 25
EXAMPLES = 15


@dataclass
class RetopicReport:
    considered: int = 0
    changed: int = 0
    unchanged: int = 0
    failed: int = 0
    applied: bool = False
    stopped: str | None = None
    #: (from, to) -> how many; None is "no topic".
    moves: Counter = field(default_factory=Counter)
    examples: list[tuple[str, str | None, str | None]] = field(default_factory=list)


def _schema(names: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {"topic": {"type": "string", "enum": [*names, NO_TOPIC]}},
        "required": ["topic"],
    }


def _messages(article: Article, topics: list[Topic]) -> list[dict]:
    lines = []
    for topic in topics:
        line = f"- {topic.name}"
        if topic.description:
            line += f": {topic.description}"
        lines.append(line)
    system = (
        "You file news articles under one topic. Judge only on the information given. "
        f'Answer in JSON: topic is the single best-matching topic by its exact name, or "{NO_TOPIC}" '
        "if none fits.\n\nTopics:\n" + "\n".join(lines)
    )
    body = article.summary or article.content or ""
    user = (
        f"Title: {article.title}\nSource: {article.source.name}\n"
        f"Summary: {body[:MAX_ARTICLE_CHARS] or '(none)'}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _choice(text: str, by_lower: dict[str, Topic]) -> tuple[bool, Topic | None]:
    """(usable, topic). Not usable: the reply was not JSON or named no topic of ours."""
    try:
        name = str(json.loads(text).get("topic", "")).strip().lower()
    except (ValueError, AttributeError):
        return False, None
    if name == NO_TOPIC:
        return True, None
    topic = by_lower.get(name)
    return (topic is not None), topic


async def retopic(
    session: AsyncSession,
    ollama: OllamaClient,
    *,
    topic_name: str | None = None,
    days: int = 30,
    limit: int | None = None,
    apply: bool = False,
    now: datetime | None = None,
) -> RetopicReport:
    """Ask the model where each candidate belongs and report (or make) the moves.

    With ``topic_name`` the candidates are the articles that mention that topic's
    keywords, or have no topic at all: a cheap way to fill a new topic without
    asking about every article. Without it, every article of the last ``days``.
    """
    now = now or utcnow()
    topics = list((await session.scalars(select(Topic).where(Topic.is_active.is_(True)))).all())
    by_lower = {t.name.lower(): t for t in topics}
    focus = None
    if topic_name:
        focus = by_lower.get(topic_name.strip().lower())
        if focus is None:
            raise ValueError(f"No active topic called {topic_name!r}.")

    posted = exists().where(PublishedPost.article_id == Article.id)
    query = (
        select(Article)
        .where(Article.duplicate_of_id.is_(None), ~posted)
        .order_by(Article.fetched_at.desc(), Article.id.desc())
    )
    if days:
        query = query.where(Article.fetched_at >= now - timedelta(days=days))
    articles = list((await session.scalars(query)).unique().all())

    if focus is not None:
        words = [str(k).strip() for k in (focus.keywords or []) if str(k).strip()]
        pattern = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE) \
            if words else None
        articles = [
            a for a in articles
            if a.topic_id is None
            or (pattern is not None and pattern.search(f"{a.title} {a.summary or ''}"))
        ]
    if limit:
        articles = articles[:limit]

    names = {t.id: t.name for t in topics}
    schema = _schema([t.name for t in topics])
    report = RetopicReport(applied=apply)
    pending = 0
    for article in articles:
        report.considered += 1
        try:
            text = await ollama.chat(_messages(article, topics), schema)
        except OllamaUnavailable as exc:
            report.stopped = str(exc)
            break
        except OllamaError:
            report.failed += 1
            continue
        usable, topic = _choice(text, by_lower)
        if not usable:
            report.failed += 1
            continue
        new_id = topic.id if topic else None
        if new_id == article.topic_id:
            report.unchanged += 1
            continue
        report.changed += 1
        old_name = names.get(article.topic_id)
        report.moves[(old_name, topic.name if topic else None)] += 1
        if len(report.examples) < EXAMPLES:
            report.examples.append((article.title, old_name, topic.name if topic else None))
        if apply:
            article.topic_id = new_id
            article.category = topic.category if topic else None
            pending += 1
            if pending >= COMMIT_EVERY:
                await session.commit()
                pending = 0
    if apply and pending:
        await session.commit()
    return report
