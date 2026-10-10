"""Scoring articles with a local Ollama model.

The model answers two questions on a 1-5 scale -- how relevant is this to the
operator's topics, and how credible is it -- and names the topic it fits.
Everything else is computed here, in code, so it is repeatable:

- ``trend_boost`` comes from matching the article against recent trends. The
  spec asked the model "does this match a trend, yes/no", which gives a
  different answer on each run and costs prompt space for the whole list.
- ``combined_score`` is ``combined_score()`` below and nowhere else.
- An article is only scored when its outlet has an outside reliability rating
  (``curator.ratings``): an unrated outlet's articles stay unscored, so the
  operator rates the outlet (or bridges it to a rated one) rather than the
  model guessing at its credibility. The rating is part of the score.

A reply that is not valid JSON, or has a value out of range, leaves the
article unscored and is logged. It is never repaired or guessed at: a score
invented to fill a gap would then be trained on.

Ratings reach the model as few-shot examples: a handful of the operator's
recent high- and low-interest articles, with the feedback they wrote. That is
how the ratings shape the scores before any fine-tuning exists.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from curator.config import CuratorSettings
from curator.models import (
    Article,
    ArticleRating,
    ArticleScore,
    OutletRating,
    Source,
    Topic,
    Trend,
)
from curator.ratings.link import link_unlinked
from curator.ratings.normalise import band_for
from curator.timeutils import utcnow

logger = logging.getLogger(__name__)

NO_TOPIC = "none"
TREND_WINDOW = timedelta(hours=48)
EXAMPLES_PER_SIDE = 3
#: Characters of summary/content given to the model per article.
MAX_ARTICLE_CHARS = 1_500

WEIGHT_RELEVANCE = 40.0
WEIGHT_TREND = 20.0
#: With no outside rating the model's factuality answer gets all of these.
WEIGHT_FACTUALITY = 40.0
#: With one, the outlet's reliability (0-1, from MBFC's number) takes the larger
#: share: it is the outside, repeatable judgement, and the model's is a guess
#: from a headline and a summary. 25 + 15 = the 40 the factuality term always had.
WEIGHT_RELIABILITY = 25.0
WEIGHT_FACTUALITY_RATED = 15.0


def combined_score(
    relevance: int,
    factuality: int,
    trend_boost: float,
    source_reliability: float | None = None,
) -> float:
    """0-100: relevance 40, trends 20, and 40 for trustworthiness.

    Each 1-5 answer is mapped onto 0-1 first, so a 1 is worth nothing rather
    than a fifth. The spec multiplied the raw 1-5 values by 0.4, which with
    its x10 scaling topped out at 42 -- under its own threshold of 65, so no
    article could ever have been suggested.

    The trust points are the model's factuality answer alone, or -- when the
    outlet has an outside reliability rating (0 worst, 1 best) -- 25 from that
    rating and 15 from the model.
    """
    boost = min(max(trend_boost, 0.0), 1.0)
    answer = (factuality - 1) / 4
    if source_reliability is None:
        trust = WEIGHT_FACTUALITY * answer
    else:
        reliability = min(max(source_reliability, 0.0), 1.0)
        trust = WEIGHT_RELIABILITY * reliability + WEIGHT_FACTUALITY_RATED * answer
    score = WEIGHT_RELEVANCE * (relevance - 1) / 4 + trust + WEIGHT_TREND * boost
    return round(score, 1)


def describe_rating(rating: OutletRating) -> str:
    """An outlet's rating in words for the prompt: no bare numbers, whose direction
    a model could misread (MBFC's runs 0 best to 10 worst)."""
    parts = []
    factual = (
        band_for(rating.raw_score).title() if rating.raw_score is not None else rating.reliability
    )
    if factual:
        parts.append(f"factual reporting {factual}")
    if rating.credibility:
        parts.append(f"credibility {rating.credibility}")
    if rating.lean:
        parts.append(f"political lean {rating.lean}")
    return "; ".join(parts)


# --- Trends ------------------------------------------------------------------

_STOPWORDS = frozenset(
    "a an and the of in on at to for vs with from by is are was be new how what why "
    "who when where today live news update".split()
)


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in _STOPWORDS}


def trend_boost_for(text: str, trends: list[Trend]) -> tuple[float, str | None]:
    """How strongly an article matches the current trends, 0-1, and which one.

    A trend matches when every significant word of it appears in the article,
    so "jerome powell" needs both words and "powell" alone does not match
    "Powell's Books". A single short word ("fed", "nba") is too ambiguous to
    count on its own and is ignored. Higher-ranked trends are worth more.
    """
    words = _tokens(text)
    best: tuple[float, str | None] = (0.0, None)
    for trend in trends:
        needed = _tokens(trend.name)
        if not needed or (len(needed) == 1 and len(next(iter(needed))) < 4):
            continue
        if not needed <= words:
            continue
        rank = trend.rank or 999
        boost = 1.0 if rank <= 10 else 0.75 if rank <= 20 else 0.5
        if boost > best[0]:
            best = (boost, trend.name)
    return best


async def recent_trends(session: AsyncSession, now: datetime) -> list[Trend]:
    return list(
        (
            await session.scalars(
                select(Trend)
                .where(Trend.detected_at >= now - TREND_WINDOW)
                .order_by(Trend.detected_at.desc(), Trend.rank)
            )
        ).all()
    )


# --- The prompt --------------------------------------------------------------


@dataclass
class Example:
    title: str
    source: str
    interest: int
    factuality: int
    feedback: str


async def rating_examples(session: AsyncSession) -> list[Example]:
    """The operator's recent clear judgements, both ways, with their reasons."""

    async def pick(condition) -> list[Example]:
        rows = (
            await session.execute(
                select(ArticleRating, Article)
                .join(Article, Article.id == ArticleRating.article_id)
                .where(condition, ArticleRating.feedback_text.is_not(None))
                .order_by(ArticleRating.created_at.desc())
                .limit(EXAMPLES_PER_SIDE)
            )
        ).all()
        return [
            Example(
                title=article.title,
                source=article.source.name,
                interest=rating.interest,
                factuality=rating.factuality,
                feedback=(rating.feedback_text or "").strip(),
            )
            for rating, article in rows
            if (rating.feedback_text or "").strip()
        ]

    return await pick(ArticleRating.interest >= 4) + await pick(ArticleRating.interest <= 2)


def build_messages(
    article: Article,
    topics: list[Topic],
    examples: list[Example],
    rating: OutletRating | None = None,
) -> list[dict]:
    topic_lines = []
    for topic in topics:
        line = f"- {topic.name}"
        if topic.category:
            line += f" [{topic.category}]"
        if topic.description:
            line += f": {topic.description}"
        if topic.keywords:
            line += f" (keywords: {', '.join(str(k) for k in topic.keywords)})"
        topic_lines.append(line)

    system = (
        "You are a news curator scoring articles for one reader. Judge each "
        "article only on the information given. Answer in JSON.\n\n"
        "relevance: 1-5, how well the article serves the reader's interests "
        "below (1 = unrelated, 5 = squarely on a topic and substantive).\n"
        "factuality: 1-5, how trustworthy the article appears, from the source's "
        "credibility and the article's own tone (1 = rumour or propaganda, "
        "5 = verified reporting or an official release).\n"
        f"topic: the single best-matching interest by its exact name, or "
        f'"{NO_TOPIC}".\n'
        "reasoning: one or two sentences.\n\n"
        "Reader interests:\n" + ("\n".join(topic_lines) or "- (none configured)")
    )

    if examples:
        shown = "\n".join(
            f'- "{ex.title}" ({ex.source}): interest {ex.interest}/5, '
            f"factuality {ex.factuality}/5. Reader said: {ex.feedback}"
            for ex in examples
        )
        system += (
            "\n\nHow this reader has rated articles recently -- follow their "
            "judgement:\n" + shown
        )

    body = article.summary or article.content or ""
    source = article.source
    described = describe_rating(rating) if rating is not None else ""
    standing = (
        f"rated by Media Bias/Fact Check: {described}"
        if described
        else f"reader-assigned credibility {source.credibility:.2f} on 0-1"
    )
    user = (
        f"Title: {article.title}\n"
        f"Source: {source.name} ({standing})\n"
        f"Published: {article.published_at.isoformat() if article.published_at else 'unknown'}\n"
        f"Summary: {body[:MAX_ARTICLE_CHARS] or '(none)'}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def reply_schema(topic_names: list[str]) -> dict:
    """The JSON schema Ollama constrains its output to (structured outputs)."""
    return {
        "type": "object",
        "properties": {
            "relevance": {"type": "integer", "minimum": 1, "maximum": 5},
            "factuality": {"type": "integer", "minimum": 1, "maximum": 5},
            "topic": {"type": "string", "enum": [*topic_names, NO_TOPIC]},
            "reasoning": {"type": "string"},
        },
        "required": ["relevance", "factuality", "topic", "reasoning"],
    }


# --- The reply ---------------------------------------------------------------


@dataclass
class ScoreReply:
    relevance: int
    factuality: int
    topic: str | None
    reasoning: str


def _scale_value(raw) -> int | None:
    # bool is an int in Python; "true" is not a score.
    if isinstance(raw, bool):
        return None
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    if not isinstance(raw, int) or not 1 <= raw <= 5:
        return None
    return raw


def parse_reply(text: str, topic_names: list[str]) -> ScoreReply | None:
    """Validate the model's answer. None for anything not exactly usable.

    The schema should make a bad answer impossible, but not every model or
    Ollama version honours it, so the answer is checked regardless.
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    relevance = _scale_value(data.get("relevance"))
    factuality = _scale_value(data.get("factuality"))
    if relevance is None or factuality is None:
        return None

    topic_raw = str(data.get("topic") or "").strip()
    by_lower = {name.lower(): name for name in topic_names}
    topic = by_lower.get(topic_raw.lower())
    if topic is None and topic_raw.lower() not in ("", NO_TOPIC):
        # A topic we do not have: the scores are still usable, the topic is not.
        logger.info("Model named an unknown topic %r; storing none.", topic_raw)

    reasoning = str(data.get("reasoning") or "").strip()[:2000]
    return ScoreReply(relevance, factuality, topic, reasoning)


# --- Ollama ------------------------------------------------------------------


class OllamaUnavailable(Exception):
    """Ollama is not running or not reachable. Stops the run: every article
    after this one would fail the same way."""


class OllamaError(Exception):
    """One request failed. The article stays unscored; the run continues."""


class OllamaClient:
    def __init__(self, client: httpx.AsyncClient, settings: CuratorSettings) -> None:
        self.client = client
        self.url = f"{settings.ollama_url}/api/chat"
        self.model = settings.ollama_model
        self.timeout = settings.ollama_timeout_seconds

    async def chat(self, messages: list[dict], schema: dict) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "format": schema,
            "stream": False,
            # Scoring is a judgement, not creative writing: the same article
            # should get the same score twice.
            "options": {"temperature": 0},
        }
        try:
            response = await self.client.post(self.url, json=payload, timeout=self.timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise OllamaUnavailable(
                f"Could not reach Ollama at {self.url}. Is it running?"
            ) from exc
        except httpx.HTTPError as exc:
            raise OllamaError(f"{exc.__class__.__name__}: {exc}") from exc

        if response.status_code == 404:
            # Ollama answers 404 for a model that has not been pulled.
            raise OllamaUnavailable(
                f"Ollama does not have the model {self.model!r}. "
                f"Run: ollama pull {self.model}"
            )
        if response.status_code >= 400:
            raise OllamaError(f"Ollama answered HTTP {response.status_code}: {response.text[:300]}")
        try:
            return response.json()["message"]["content"]
        except (ValueError, KeyError, TypeError) as exc:
            raise OllamaError("Ollama's answer had no message content.") from exc


# --- Storing -----------------------------------------------------------------


async def save_score(
    session: AsyncSession,
    article: Article,
    reply: ScoreReply,
    *,
    topics_by_name: dict[str, Topic],
    trends: list[Trend],
    model_version: str,
    now: datetime,
    source_reliability: float | None = None,
) -> ArticleScore:
    """Write (or overwrite) an article's score. One row per article, ever."""
    text = f"{article.title} {article.summary or ''}"
    boost, match = trend_boost_for(text, trends)

    score = await session.scalar(
        select(ArticleScore).where(ArticleScore.article_id == article.id)
    )
    if score is None:
        score = ArticleScore(article_id=article.id)
        session.add(score)

    score.relevance = reply.relevance
    score.factuality = reply.factuality
    score.trend_boost = boost
    score.trending_match = match[:500] if match else None
    score.source_reliability = source_reliability
    score.combined_score = combined_score(
        reply.relevance, reply.factuality, boost, source_reliability
    )
    score.reasoning = reply.reasoning or None
    score.model_version = model_version
    score.scored_at = now

    topic = topics_by_name.get(reply.topic) if reply.topic else None
    article.topic_id = topic.id if topic else None
    article.category = topic.category if topic else None
    return score


@dataclass
class ScoringReport:
    scored: int = 0
    rejected: int = 0
    errors: int = 0
    stopped: str | None = None
    results: list[tuple[str, float]] = field(default_factory=list)


def keyword_matches(text: str, keywords: list | None) -> bool:
    """Whether any keyword appears in ``text``; a phrase needs all its words."""
    words = _tokens(text)
    for keyword in keywords or []:
        needed = _tokens(str(keyword))
        if needed and needed <= words:
            return True
    return False


async def unscored_articles(
    session: AsyncSession, limit: int, topics: list[Topic] | None = None
) -> list[Article]:
    """Up to ``limit`` unscored articles: one per topic first, then newest first.

    Only articles whose outlet has a reliability rating; link sources first
    (``ratings.link.link_unlinked``) or newly arrived outlets are not seen.

    An unscored article has no topic yet -- the model assigns it -- so the
    topic pass guesses from the topic's keywords. The guess only chooses the
    batch; the model still files each article. Topics are served fewest
    candidates first, so an article matching both a rare and a common topic
    goes to the rare one.
    """
    pool = list(
        (
            await session.scalars(
                select(Article)
                .join(Source, Source.id == Article.source_id)
                .join(OutletRating, OutletRating.id == Source.outlet_rating_id)
                .outerjoin(ArticleScore, ArticleScore.article_id == Article.id)
                .where(
                    ArticleScore.id.is_(None),
                    Article.duplicate_of_id.is_(None),
                    # An outlet with no outside rating is not scored: see the
                    # module docstring.
                    OutletRating.reliability_score.is_not(None),
                )
                .order_by(Article.fetched_at.desc(), Article.id.desc())
            )
        )
        .unique()
        .all()
    )

    texts = {a.id: f"{a.title} {a.summary or ''}" for a in pool}
    candidates = {
        topic.name: [a for a in pool if keyword_matches(texts[a.id], topic.keywords)]
        for topic in topics or []
    }
    picked: list[Article] = []
    taken: set[int] = set()
    for name, matches in sorted(candidates.items(), key=lambda item: len(item[1])):
        if len(picked) >= limit:
            break
        choice = next((a for a in matches if a.id not in taken), None)
        if choice is None:
            logger.info("No unscored article matched topic %r this batch.", name)
            continue
        picked.append(choice)
        taken.add(choice.id)

    for article in pool:
        if len(picked) >= limit:
            break
        if article.id not in taken:
            picked.append(article)
            taken.add(article.id)
    return picked


async def score_pending(
    session: AsyncSession,
    ollama: OllamaClient,
    *,
    limit: int,
    dry_run: bool = False,
    now: datetime | None = None,
) -> ScoringReport:
    """Score up to ``limit`` unscored articles, committing after each one."""
    now = now or utcnow()
    report = ScoringReport()

    topics = list(
        (await session.scalars(select(Topic).where(Topic.is_active.is_(True)))).all()
    )
    topics_by_name = {topic.name: topic for topic in topics}
    topic_names = list(topics_by_name)
    schema = reply_schema(topic_names)
    examples = await rating_examples(session)
    trends = await recent_trends(session, now)
    await link_unlinked(session)

    for article in await unscored_articles(session, limit, topics):
        rating = await session.get(OutletRating, article.source.outlet_rating_id)
        reliability = rating.reliability_score if rating is not None else None
        messages = build_messages(article, topics, examples, rating)
        try:
            raw = await ollama.chat(messages, schema)
        except OllamaUnavailable as exc:
            report.stopped = str(exc)
            logger.error("%s", exc)
            break
        except OllamaError as exc:
            report.errors += 1
            logger.warning("Scoring article %s failed: %s", article.id, exc)
            continue

        reply = parse_reply(raw, topic_names)
        if reply is None:
            report.rejected += 1
            logger.warning(
                "Article %s left unscored; the model's reply was unusable: %.300s",
                article.id,
                raw,
            )
            continue

        score = combined_score(
            reply.relevance,
            reply.factuality,
            trend_boost_for(f"{article.title} {article.summary or ''}", trends)[0],
            reliability,
        )
        report.results.append((article.title, score))
        report.scored += 1
        if dry_run:
            continue

        await save_score(
            session,
            article,
            reply,
            topics_by_name=topics_by_name,
            trends=trends,
            model_version=ollama.model,
            now=now,
            source_reliability=reliability,
        )
        await session.commit()

    return report
