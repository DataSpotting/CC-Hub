"""Scoring articles with a local Ollama model.

The model answers one question on a 1-5 scale -- how relevant is this to the
operator's topics -- and names the topic it fits. It is not asked how credible
the article is: from a headline and a summary that is a guess, and the outlet's
outside reliability rating (``curator.ratings``) says it repeatably.
Everything else is computed here, in code, so it is repeatable:

- ``trend_boost`` comes from matching the article against recent trends. The
  spec asked the model "does this match a trend, yes/no", which gives a
  different answer on each run and costs prompt space for the whole list.
- ``combined_score`` is ``combined_score()`` below and nowhere else.
- An article is only scored when its outlet has an outside reliability rating
  (``curator.ratings``): an unrated outlet's articles stay unscored, so the
  operator rates the outlet (or bridges it to a rated one) rather than the
  model guessing at its credibility. The rating is 40 of the 100 points.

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
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator import trends as trend_service
from hub.curator.config import CuratorSettings
from hub.curator.models import (
    EMAIL_SOURCE,
    Article,
    ArticleRating,
    ArticleScore,
    OutletRating,
    Source,
    Topic,
    Trend,
)
from hub.curator.ratings.link import link_unlinked
from hub.curator.timeutils import utcnow
from hub.curator.words import tokens

logger = logging.getLogger(__name__)

NO_TOPIC = "none"
TREND_WINDOW = timedelta(hours=48)
#: How long a story stays worth reading, as the model judges it while scoring.
#: "lasting" ones (studies, reports, guidance) are kept far longer by the prune.
SHELF_NEWS = "news"
SHELF_LASTING = "lasting"
SHELF_LIVES = (SHELF_NEWS, SHELF_LASTING)
EXAMPLES_PER_SIDE = 3
#: Characters of summary/content given to the model per article.
MAX_ARTICLE_CHARS = 1_500

WEIGHT_RELEVANCE = 40.0
WEIGHT_TREND = 20.0
#: All of the trust points are the outlet's outside reliability rating (0-1,
#: from MBFC's number). The model's own factuality answer used to share them and
#: is no longer counted: from a headline and a summary it is a guess, where the
#: rating is repeatable. When a second rater's data arrives, this is the one
#: weight to split between the raters.
WEIGHT_RELIABILITY = 40.0


def combined_score(relevance: int, trend_boost: float, source_reliability: float) -> float:
    """0-100: relevance 40, trends 20, and 40 for the outlet's reliability rating.

    The relevance answer is mapped onto 0-1 first (1-5 -> 0-1), so a 1 is worth
    nothing rather than a fifth. The spec multiplied the raw 1-5 values by 0.4,
    which with its x10 scaling topped out at 42 -- under its own threshold of 65,
    so no article could ever have been suggested. ``source_reliability`` is 0
    (worst) to 1 (best); there is no unrated case, because an unrated outlet's
    articles are not scored.
    """
    boost = min(max(trend_boost, 0.0), 1.0)
    reliability = min(max(source_reliability, 0.0), 1.0)
    score = (
        WEIGHT_RELEVANCE * (relevance - 1) / 4
        + WEIGHT_RELIABILITY * reliability
        + WEIGHT_TREND * boost
    )
    return round(score, 1)


# --- Trends ------------------------------------------------------------------


def trend_boost_for(text: str, trends: list[Trend]) -> tuple[float, str | None]:
    """How strongly an article matches the current trends, 0-1, and which one.

    A trend matches when every significant word of it appears in the article,
    so "jerome powell" needs both words and "powell" alone does not match
    "Powell's Books". A single short word ("fed", "nba") is too ambiguous to
    count on its own and is ignored. Higher-ranked trends are worth more.
    """
    words = tokens(text)
    best: tuple[float, str | None] = (0.0, None)
    for trend in trends:
        needed = tokens(trend.name)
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
                # Search terms only: a headline or a post title is a story, and
                # an article would "match" the very story it was fetched for.
                .where(Trend.detected_at >= now - TREND_WINDOW, Trend.url.is_(None))
                .order_by(Trend.detected_at.desc(), Trend.rank.asc().nulls_first())
            )
        ).all()
    )


# --- The prompt --------------------------------------------------------------


#: Reasons about trust. Never put in the prompt: the model does not judge trust,
#: and a hint could only bleed into relevance (the reliability rating covers it).
TRUST_REASONS = frozenset({"factual", "not factual"})


@dataclass
class Example:
    title: str
    source: str
    interest: int
    feedback: str
    reasons: list[str] = field(default_factory=list)


async def rating_examples(session: AsyncSession) -> list[Example]:
    """The operator's recent clear judgements, both ways, with their reasons.

    A rating counts when it says why: a note, or a picked reason other than a
    trust one. Without either it is only a number, and teaches the model nothing.
    """

    async def pick(condition) -> list[Example]:
        rows = (
            await session.execute(
                select(ArticleRating, Article)
                .join(Article, Article.id == ArticleRating.article_id)
                .where(
                    condition,
                    or_(ArticleRating.feedback_text.is_not(None),
                        ArticleRating.reasons.is_not(None)),
                )
                .order_by(ArticleRating.created_at.desc())
                # Rows whose only reasons are trust ones are dropped below, so
                # ask for spare ones rather than come up short.
                .limit(EXAMPLES_PER_SIDE * 3)
            )
        ).all()
        examples = []
        for rating, article in rows:
            feedback = (rating.feedback_text or "").strip()
            reasons = [r for r in rating.reasons or [] if r not in TRUST_REASONS]
            if feedback or reasons:
                examples.append(Example(
                    title=article.title,
                    source=article.source.name,
                    interest=rating.interest,
                    feedback=feedback,
                    reasons=reasons,
                ))
        return examples[:EXAMPLES_PER_SIDE]

    return await pick(ArticleRating.interest >= 4) + await pick(ArticleRating.interest <= 2)


def _example_line(ex: Example) -> str:
    line = f'- "{ex.title}" ({ex.source}): interest {ex.interest}/5.'
    if ex.reasons:
        line += f" Reasons: {', '.join(ex.reasons)}."
    if ex.feedback:
        line += f" Reader said: {ex.feedback}"
    return line


def build_messages(article: Article, topics: list[Topic], examples: list[Example]) -> list[dict]:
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
        f"topic: the single best-matching interest by its exact name, or "
        f'"{NO_TOPIC}".\n'
        f'shelf_life: "{SHELF_LASTING}" if the story stays useful well past this '
        "week's news -- a study or research finding, a report or data release, "
        f'official guidance, an explainer -- otherwise "{SHELF_NEWS}".\n'
        "reasoning: one or two sentences.\n\n"
        "Reader interests:\n" + ("\n".join(topic_lines) or "- (none configured)")
    )

    if examples:
        shown = "\n".join(_example_line(ex) for ex in examples)
        system += (
            "\n\nHow this reader has rated articles recently -- follow their "
            "judgement:\n" + shown
        )

    body = article.summary or article.content or ""
    user = (
        f"Title: {article.title}\n"
        f"Source: {article.source.name}\n"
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
            "topic": {"type": "string", "enum": [*topic_names, NO_TOPIC]},
            "shelf_life": {"type": "string", "enum": list(SHELF_LIVES)},
            "reasoning": {"type": "string"},
        },
        "required": ["relevance", "topic", "shelf_life", "reasoning"],
    }


# --- The reply ---------------------------------------------------------------


@dataclass
class ScoreReply:
    relevance: int
    topic: str | None
    reasoning: str
    #: SHELF_NEWS or SHELF_LASTING; None when the model gave neither.
    shelf_life: str | None = None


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
    if relevance is None:
        return None

    topic_raw = str(data.get("topic") or "").strip()
    by_lower = {name.lower(): name for name in topic_names}
    topic = by_lower.get(topic_raw.lower())
    if topic is None and topic_raw.lower() not in ("", NO_TOPIC):
        # A topic we do not have: the scores are still usable, the topic is not.
        logger.info("Model named an unknown topic %r; storing none.", topic_raw)

    reasoning = str(data.get("reasoning") or "").strip()[:2000]
    # Unlike relevance, a missing or odd shelf life leaves the score usable: it
    # is stored as unknown (never guessed) and the story counts as ordinary news.
    shelf = str(data.get("shelf_life") or "").strip().lower()
    return ScoreReply(relevance, topic, reasoning, shelf if shelf in SHELF_LIVES else None)


# --- Ollama ------------------------------------------------------------------


class OllamaUnavailable(Exception):
    """Ollama is not running or not reachable. The article is marked and goes
    first next run; a few in a row stop the run, since the rest would fail too."""


class OllamaError(Exception):
    """One request failed. The article stays unscored; the run continues."""


#: How long to wait for Ollama to accept a connection. Ollama is on another
#: machine now (the PC, from the home server): a PC that is off, or whose
#: firewall drops the packets, never refuses, so with the whole
#: ``OLLAMA_TIMEOUT_SECONDS`` as the connect timeout every draft or article
#: waited two minutes to learn nothing. A handshake on the home network takes
#: milliseconds; the long timeout stays for the answer, which includes loading
#: the model.
OLLAMA_CONNECT_SECONDS = 10.0
#: The most tokens a reply may run to. Every reply here is a small JSON object
#: (a score with its reasoning, a headline and a post), well under this. Without
#: a cap Ollama's default is to generate without end, and a model that drifts
#: inside a JSON schema -- whitespace, a run-on string -- then never stops and
#: every call ends in a read timeout instead of an unusable reply.
MAX_REPLY_TOKENS = 1024


def ollama_timeout(settings: CuratorSettings) -> httpx.Timeout:
    """A short wait to connect, the full ``OLLAMA_TIMEOUT_SECONDS`` for the answer."""
    total = settings.ollama_timeout_seconds
    return httpx.Timeout(total, connect=min(OLLAMA_CONNECT_SECONDS, total))


#: Ollama's own context window is small (2048 tokens in older versions, 4096
#: since) and it cuts a longer prompt silently, from the start -- the system
#: prompt first. A summary carries the article and 20 examples, so a drafting
#: client (``fit_context``) asks for a window that fits a long prompt. Only then,
#: and never for scoring: a different window reloads the model, and scoring stays
#: as repeatable as it was.
DEFAULT_CONTEXT = 2048
MAX_CONTEXT = 32_768


def context_for(messages: list[dict]) -> int | None:
    """The context window a prompt needs, or None when Ollama's default fits it.
    About three characters a token, which overestimates for English, plus the reply."""
    needed = sum(len(str(m.get("content") or "")) for m in messages) // 3 + MAX_REPLY_TOKENS
    if needed <= DEFAULT_CONTEXT:
        return None
    size = 4096
    while size < needed and size < MAX_CONTEXT:
        size *= 2
    return size


class OllamaClient:
    def __init__(self, client: httpx.AsyncClient, settings: CuratorSettings) -> None:
        self.client = client
        self.settings = settings
        self.url = f"{settings.ollama_url}/api/chat"
        self.model = settings.ollama_model
        self.timeout = ollama_timeout(settings)
        #: Ask for a context window that fits a long prompt (drafting only).
        self.fit_context = False

    async def chat(self, messages: list[dict], schema: dict) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "format": schema,
            "stream": False,
            # Scoring is a judgement, not creative writing: the same article
            # should get the same score twice.
            "options": {"temperature": 0, "num_predict": MAX_REPLY_TOKENS,
                        **({"num_ctx": ctx} if self.fit_context and (ctx := context_for(messages)) else {})},
        }
        try:
            response = await self.client.post(self.url, json=payload, timeout=self.timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise OllamaUnavailable(
                f"Could not reach Ollama at {self.url}. Is it running?"
            ) from exc
        except httpx.ReadTimeout as exc:
            # httpx's own message is empty here, which left "ReadTimeout: " on
            # the page and nothing to act on.
            raise OllamaError(
                f"Ollama took longer than {self.settings.ollama_timeout_seconds:.0f} seconds "
                f"to answer with {self.model!r}. The model may still be loading, or busy with "
                "a scoring run; try again shortly, or raise OLLAMA_TIMEOUT_SECONDS."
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
    source_reliability: float,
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
    score.trend_boost = boost
    score.trending_match = match[:500] if match else None
    score.source_reliability = source_reliability
    score.combined_score = combined_score(reply.relevance, boost, source_reliability)
    score.reasoning = reply.reasoning or None
    score.shelf_life = reply.shelf_life
    score.model_version = model_version
    score.scored_at = now
    article.score_failures = 0
    article.score_error = article.score_error_kind = article.score_failed_at = None

    topic = topics_by_name.get(reply.topic) if reply.topic else None
    article.topic_id = topic.id if topic else None
    article.category = topic.category if topic else None
    return score


@dataclass
class ScoringReport:
    scored: int = 0
    rejected: int = 0
    errors: int = 0
    #: Articles Ollama could not be reached for; they are first in the next run.
    unavailable: int = 0
    #: What Ollama said the last time it could not be used (e.g. the
    #: ``ollama pull`` line), whether or not the run went on past it.
    unavailable_error: str | None = None
    #: Set only when the run ended early: Ollama failing again and again, or
    #: the ``max_minutes`` cap.
    stopped: str | None = None
    results: list[tuple[str, float]] = field(default_factory=list)
    #: Same-story copies folded into their best-rated outlet before picking
    #: (``curator.stories``), and how they were matched or why it failed.
    folded: int = 0
    folded_note: str | None = None
    #: The run stopped because Ollama kept failing (the PC went off, say), so
    #: it did not finish its work and Catch up may run again today.
    ollama_halted: bool = False

    @property
    def finished(self) -> bool:
        return not self.ollama_halted and not (self.unavailable and not self.scored)


def keywords_in(words: set[str], keywords: list | None) -> bool:
    """Whether any keyword is among ``words`` (a text's ``tokens``); a phrase
    needs all its words."""
    for keyword in keywords or []:
        needed = tokens(str(keyword))
        if needed and needed <= words:
            return True
    return False


#: Why an attempt failed (``Article.score_error_kind``).
FAIL_OLLAMA, FAIL_REPLY, FAIL_ERROR = "ollama", "reply", "error"
#: In a row, before a run gives up: Ollama is off and every article would fail.
MAX_CONSECUTIVE_UNAVAILABLE = 3


def _eligible():
    """Unscored, not a duplicate, and its outlet has a reliability rating."""
    return (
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


async def eligible_pool(session: AsyncSession) -> list[Article]:
    return list((await session.scalars(_eligible())).unique().all())


def pick_batch(
    pool: list[Article],
    limit: int,
    topics: list[Topic] | None = None,
    words: dict[int, set[str]] | None = None,
) -> list[Article]:
    """Up to ``limit`` of ``pool`` (newest first): retries after an Ollama
    failure, then one per topic, then newest first, then unusable replies.

    An article Ollama could not be reached for was not at fault, so it goes to
    the front. One whose reply was unusable goes last, so a story the model
    cannot read never crowds out fresh ones. In between, an unscored article
    has no topic yet -- the model assigns it -- so the topic pass guesses from
    the topic's keywords. The guess only chooses the batch; the model still
    files each article. Topics are served fewest candidates first, so an
    article matching both a rare and a common topic goes to the rare one.
    ``words`` caches each article's words across the batches of one run, which
    would otherwise tokenise the whole pool again for every batch.
    """
    retry = sorted(
        (a for a in pool if a.score_error_kind == FAIL_OLLAMA),
        key=lambda a: (a.score_failed_at or datetime.min, a.id),
    )
    broken = [a for a in pool if a.score_error_kind in (FAIL_REPLY, FAIL_ERROR)]
    fresh = [a for a in pool if a.score_error_kind not in (FAIL_OLLAMA, FAIL_REPLY, FAIL_ERROR)]

    picked: list[Article] = retry[:limit]
    taken: set[int] = {a.id for a in picked}

    words = {} if words is None else words
    for a in fresh:
        if a.id not in words:
            words[a.id] = tokens(f"{a.title} {a.summary or ''}")
    candidates = {
        topic.name: [a for a in fresh if keywords_in(words[a.id], topic.keywords)]
        for topic in topics or []
    }
    for name, matches in sorted(candidates.items(), key=lambda item: len(item[1])):
        if len(picked) >= limit:
            break
        choice = next((a for a in matches if a.id not in taken), None)
        if choice is None:
            logger.info("No unscored article matched topic %r this batch.", name)
            continue
        picked.append(choice)
        taken.add(choice.id)

    for article in [*fresh, *broken]:
        if len(picked) >= limit:
            break
        if article.id not in taken:
            picked.append(article)
            taken.add(article.id)
    return picked


# --- Why an article is not scored --------------------------------------------


@dataclass(frozen=True)
class Reason:
    #: "duplicate", "unrated", "no_number", "ollama", "reply", "error", "waiting".
    code: str
    text: str
    at: datetime | None = None
    #: Whether the operator can fix it on the Ratings page.
    rate_outlet: bool = False


def unscored_reason(article: Article) -> Reason:
    """Why an unscored article has no score, for the page that shows it."""
    if article.duplicate_of_id is not None:
        return Reason("duplicate", f"Duplicate of article #{article.duplicate_of_id}; duplicates are not scored.")
    rating = article.source.rating if article.source is not None else None
    if rating is None:
        return Reason(
            "unrated", "Its outlet has no outside rating, so it is not scored. Link it to a rated outlet or rate it yourself.",
            rate_outlet=True,
        )
    if rating.reliability_score is None:
        return Reason(
            "no_number",
            f"Its outlet is matched ({rating.outlet_name}) but the rating has no usable reliability"
            f" ({rating.reliability or 'blank'}). Rate it yourself to score its articles.",
            rate_outlet=True,
        )
    detail = (article.score_error or "").strip()
    if article.score_error_kind == FAIL_OLLAMA:
        return Reason("ollama", f"Ollama was not available: {detail} It goes first in the next batch.", article.score_failed_at)
    if article.score_error_kind == FAIL_REPLY:
        return Reason(
            "reply", f"The model's reply was unusable ({article.score_failures} tries): {detail}", article.score_failed_at
        )
    if article.score_error_kind:
        return Reason("error", f"Scoring failed: {detail}", article.score_failed_at)
    return Reason("waiting", "Waiting its turn: scoring takes the newest articles first.")


@dataclass
class ScoringStatus:
    waiting: int = 0
    oldest: datetime | None = None
    ollama_retry: int = 0
    reply_failed: int = 0
    unrated: int = 0
    no_number: int = 0
    duplicates: int = 0


async def scoring_status(session: AsyncSession) -> ScoringStatus:
    """What is in the scoring queue, and what is not in it and why."""
    status = ScoringStatus()
    eligible = _eligible().order_by(None).subquery()
    status.waiting = int(await session.scalar(select(func.count()).select_from(eligible)) or 0)
    status.oldest = await session.scalar(select(func.min(eligible.c.fetched_at)))
    for kinds, field_name in (((FAIL_OLLAMA,), "ollama_retry"), ((FAIL_REPLY, FAIL_ERROR), "reply_failed")):
        setattr(status, field_name, int(await session.scalar(
            select(func.count()).select_from(eligible).where(eligible.c.score_error_kind.in_(kinds))
        ) or 0))

    unscored = (
        select(func.count(Article.id))
        .outerjoin(ArticleScore, ArticleScore.article_id == Article.id)
        .where(ArticleScore.id.is_(None))
    )
    status.duplicates = int(await session.scalar(unscored.where(Article.duplicate_of_id.is_not(None))) or 0)
    # Email items are never scored, so they are not "waiting on an outlet rating".
    plain = (
        unscored.where(Article.duplicate_of_id.is_(None))
        .join(Source, Source.id == Article.source_id)
        .where(Source.source_type != EMAIL_SOURCE)
    )
    status.unrated = int(await session.scalar(plain.where(Source.outlet_rating_id.is_(None))) or 0)
    status.no_number = int(await session.scalar(
        plain.join(OutletRating, OutletRating.id == Source.outlet_rating_id)
        .where(OutletRating.reliability_score.is_(None))
    ) or 0)
    return status


# --- Scoring -----------------------------------------------------------------


@dataclass
class _Context:
    topics: list[Topic]
    topics_by_name: dict[str, Topic]
    topic_names: list[str]
    schema: dict
    examples: list
    trends: list[Trend]


async def _context(
    session: AsyncSession, now: datetime, settings: CuratorSettings | None = None
) -> _Context:
    wide = settings.wide_trend_boards if settings is not None else 3
    topics = list(
        (await session.scalars(select(Topic).where(Topic.is_active.is_(True)))).all()
    )
    names = [t.name for t in topics]
    return _Context(
        topics=topics,
        topics_by_name={t.name: t for t in topics},
        topic_names=names,
        schema=reply_schema(names),
        examples=await rating_examples(session),
        # Search terms, plus topics found on several boards at once (a topic on
        # `wide` boards or more is the full boost, on two a lesser one).
        trends=[
            *await recent_trends(session, now),
            *await trend_service.cluster_trends(session, now, window=TREND_WINDOW, wide=wide),
        ],
    )


async def _record_failure(
    session: AsyncSession, article: Article, kind: str, message: str, now: datetime
) -> None:
    article.score_failures = (article.score_failures or 0) + 1
    article.score_error_kind = kind
    article.score_error = message[:500]
    article.score_failed_at = now
    await session.commit()


async def _attempt(
    session: AsyncSession,
    ollama: OllamaClient,
    article: Article,
    ctx: _Context,
    now: datetime,
    *,
    dry_run: bool,
) -> tuple[str, float | str]:
    """One article. ``("scored", score)``, ``("rejected", raw reply)``,
    ``("error", message)`` or ``("unrated", "")``. Raises ``OllamaUnavailable``."""
    rating_id = article.source.outlet_rating_id
    rating = await session.get(OutletRating, rating_id) if rating_id else None
    reliability = rating.reliability_score if rating is not None else None
    if reliability is None:
        return "unrated", ""
    messages = build_messages(article, ctx.topics, ctx.examples)
    try:
        raw = await ollama.chat(messages, ctx.schema)
    except OllamaError as exc:
        return "error", str(exc)
    reply = parse_reply(raw, ctx.topic_names)
    if reply is None:
        return "rejected", raw
    score = combined_score(
        reply.relevance,
        trend_boost_for(f"{article.title} {article.summary or ''}", ctx.trends)[0],
        reliability,
    )
    if not dry_run:
        await save_score(
            session, article, reply, topics_by_name=ctx.topics_by_name, trends=ctx.trends,
            model_version=ollama.model, now=now, source_reliability=reliability,
        )
        await session.commit()
    return "scored", score


async def score_article(
    session: AsyncSession, ollama: OllamaClient, article: Article, *, now: datetime | None = None
) -> tuple[str, float | str]:
    """Score one article now, by hand: whatever state it was in, a duplicate or
    one that keeps failing included. Needs an outlet rating like any scoring;
    ``"unrated"`` says it has none. Failures are recorded on the article."""
    now = now or utcnow()
    ctx = await _context(session, now, ollama.settings)
    try:
        outcome = await _attempt(session, ollama, article, ctx, now, dry_run=False)
    except OllamaUnavailable as exc:
        await _record_failure(session, article, FAIL_OLLAMA, str(exc), now)
        raise
    kind, value = outcome
    if kind == "rejected":
        await _record_failure(session, article, FAIL_REPLY, f"{str(value)[:200]}", now)
    elif kind == "error":
        await _record_failure(session, article, FAIL_ERROR, str(value), now)
    return outcome


async def score_pending(
    session: AsyncSession,
    ollama: OllamaClient,
    *,
    limit: int,
    dry_run: bool = False,
    now: datetime | None = None,
    drain: bool = False,
    max_minutes: int = 0,
    until: datetime | None = None,
) -> ScoringReport:
    """Score unscored articles in batches of ``limit``.

    One batch by default; with ``drain`` it keeps taking batches until nothing
    eligible is left (or ``max_minutes`` pass), because a fixed batch per cycle
    fell far behind the intake. A failure never ends the run: the article is
    marked with why, skipped for the rest of this run, and tried again in the
    next -- an Ollama failure at the front of it. Only
    ``MAX_CONSECUTIVE_UNAVAILABLE`` Ollama failures in a row stop the run,
    since every article after them would fail the same way. ``until`` (naive
    UTC, by the real clock) is the scoring window's end: the operator may switch
    the PC off then, and each article after it would only fail.
    """
    now = now or utcnow()
    started = time.monotonic()
    report = ScoringReport()
    ctx = await _context(session, now, ollama.settings)
    await link_unlinked(session)
    # Fold each story's copies into the best-rated outlet's before picking, so
    # Ollama scores a story once. Never fatal: scoring every copy is the old way.
    # Its own session: a failure there must not leave this one needing a
    # rollback, which would expire the topics already loaded for the prompts.
    from hub.curator import stories

    try:
        async with AsyncSession(session.bind, expire_on_commit=False) as own:
            folded = await stories.fold_same_stories(own, ollama.client, ollama.settings, now=now, dry_run=dry_run)
        report.folded, report.folded_note = folded.folded, folded.note
    except Exception as exc:
        logger.exception("Folding same-story articles failed; scoring every copy.")
        report.folded_note = f"Folding same-story articles failed: {exc.__class__.__name__}: {exc}"

    pool = await eligible_pool(session)
    done: set[int] = set()
    words: dict[int, set[str]] = {}
    unavailable_in_a_row = 0
    halted = False
    while not halted:
        batch = pick_batch([a for a in pool if a.id not in done], limit, ctx.topics, words)
        if not batch:
            break
        for article in batch:
            if until is not None and utcnow() >= until:
                report.stopped = "The scoring window closed; the next window carries on."
                halted = True
                break
            done.add(article.id)
            try:
                kind, value = await _attempt(session, ollama, article, ctx, now, dry_run=dry_run)
            except OllamaUnavailable as exc:
                report.unavailable += 1
                report.unavailable_error = str(exc)
                logger.error("%s", exc)
                unavailable_in_a_row += 1
                if not dry_run:
                    await _record_failure(session, article, FAIL_OLLAMA, str(exc), now)
                if unavailable_in_a_row >= MAX_CONSECUTIVE_UNAVAILABLE:
                    # Only now has the run stopped; one failure it carried on
                    # past is counted in ``unavailable``, not reported as a stop.
                    report.stopped = str(exc)
                    report.ollama_halted = True
                    halted = True
                    break
                continue
            unavailable_in_a_row = 0
            if kind == "scored":
                report.results.append((article.title, float(value)))
                report.scored += 1
            elif kind == "rejected":
                report.rejected += 1
                logger.warning(
                    "Article %s left unscored; the model's reply was unusable: %.300s",
                    article.id, value,
                )
                if not dry_run:
                    await _record_failure(session, article, FAIL_REPLY, str(value)[:200], now)
            elif kind == "error":
                report.errors += 1
                logger.warning("Scoring article %s failed: %s", article.id, value)
                if not dry_run:
                    await _record_failure(session, article, FAIL_ERROR, str(value), now)
        if not drain:
            break
        if max_minutes and time.monotonic() - started > max_minutes * 60:
            report.stopped = f"Stopped after {max_minutes} minutes; the next run carries on."
            break

    return report


# --- Comparing models ----------------------------------------------------------


@dataclass
class ModelTrial:
    model: str
    #: One per sampled article, in order: (relevance 1-5, combined 0-100) or None.
    answers: list[tuple[int, float] | None] = field(default_factory=list)
    seconds: list[float] = field(default_factory=list)
    rejected: int = 0
    errors: int = 0
    #: Why the model was not tried, e.g. not pulled.
    skipped: str | None = None


@dataclass
class Comparison:
    articles: list[Article] = field(default_factory=list)
    trials: list[ModelTrial] = field(default_factory=list)


async def comparison_sample(session: AsyncSession, limit: int) -> list[Article]:
    """Already-scored articles to try models on: the ones you rated first (your
    own judgement is the yardstick), then a spread across topics, newest first."""
    scored = (
        await session.scalars(
            select(Article)
            .join(ArticleScore, ArticleScore.article_id == Article.id)
            .where(Article.duplicate_of_id.is_(None))
            .order_by(Article.fetched_at.desc(), Article.id.desc())
        )
    ).unique().all()
    rated = [a for a in scored if a.ratings][:limit]
    taken = {a.id for a in rated}
    topics = list((await session.scalars(select(Topic).where(Topic.is_active.is_(True)))).all())
    rest = pick_batch([a for a in scored if a.id not in taken], limit - len(rated), topics) if limit > len(rated) else []
    return [*rated, *rest]


async def compare_models(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    models: list[str],
    *,
    limit: int = 20,
    now: datetime | None = None,
) -> Comparison:
    """Run each model over the same sample and report; writes nothing.

    Not ``_attempt``: that stores a score and marks failures, and a comparison
    must change nothing. Each model's first answer is slow (Ollama loads it), so
    ``seconds`` keeps every timing and the caller leaves the first out. The GPU
    is cleared before each model and after the last (``free_gpu``), as for a
    draft trial: a model loaded partly onto the CPU beside the last one is slow
    for reasons that are not its own.
    """
    now = now or utcnow()
    result = Comparison(articles=await comparison_sample(session, limit))
    ctx = await _context(session, now, settings)
    try:
        for model in models:
            await free_gpu(client, settings)
            await _compare_one(client, settings, model, result, ctx)
    finally:
        await free_gpu(client, settings)
    return result


async def _compare_one(
    client: httpx.AsyncClient, settings: CuratorSettings, model: str, result: Comparison, ctx: _Context
) -> None:
    trial = ModelTrial(model=model)
    result.trials.append(trial)
    ollama = OllamaClient(client, settings.model_copy(update={"ollama_model": model}))
    for article in result.articles:
        rating = article.source.rating if article.source is not None else None
        reliability = rating.reliability_score if rating is not None else None
        if reliability is None:
            trial.answers.append(None)
            continue
        started = time.monotonic()
        try:
            raw = await ollama.chat(build_messages(article, ctx.topics, ctx.examples), ctx.schema)
        except OllamaUnavailable as exc:
            trial.skipped = str(exc)
            trial.answers = []
            break
        except OllamaError:
            trial.errors += 1
            trial.answers.append(None)
            continue
        trial.seconds.append(time.monotonic() - started)
        reply = parse_reply(raw, ctx.topic_names)
        if reply is None:
            trial.rejected += 1
            trial.answers.append(None)
            continue
        boost = trend_boost_for(f"{article.title} {article.summary or ''}", ctx.trends)[0]
        trial.answers.append((reply.relevance, combined_score(reply.relevance, boost, reliability)))


# --- Which models are installed ------------------------------------------------


async def ollama_answers(client: httpx.AsyncClient, settings: CuratorSettings,
                         timeout: float = 3.0) -> bool:
    """Whether Ollama is up: the PC it runs on may be off, and is outside the
    scoring window. A model list is the cheapest thing to ask for."""
    try:
        response = await client.get(f"{settings.ollama_url}/api/tags", timeout=timeout)
    except httpx.HTTPError:
        return False
    return response.status_code < 400


@dataclass(frozen=True)
class InstalledModel:
    name: str
    size_gb: float


async def installed_models(client: httpx.AsyncClient, settings: CuratorSettings) -> list[InstalledModel]:
    """The models Ollama has, for choosing which to try. Embedding models are
    left out: they cannot write a draft. Raises ``OllamaUnavailable``."""
    url = f"{settings.ollama_url}/api/tags"
    try:
        response = await client.get(url, timeout=10.0)
    except httpx.HTTPError as exc:
        raise OllamaUnavailable(f"Could not reach Ollama at {url}. Is it running?") from exc
    if response.status_code >= 400:
        raise OllamaUnavailable(f"Ollama answered HTTP {response.status_code}.")
    try:
        listed = response.json().get("models") or []
    except ValueError as exc:
        raise OllamaUnavailable("Ollama's model list was not JSON.") from exc
    found = []
    for item in listed:
        name = str(item.get("name") or item.get("model") or "")
        family = str((item.get("details") or {}).get("family") or "").lower()
        if not name or "embed" in name.lower() or family in ("bert", "nomic-bert"):
            continue
        found.append(InstalledModel(name, round(float(item.get("size") or 0) / 1e9, 1)))
    return sorted(found, key=lambda m: m.name)


async def free_gpu(client: httpx.AsyncClient, settings: CuratorSettings) -> list[str]:
    """Ask Ollama to unload every model it has loaded, and return their names.

    Used around a model trial so each model starts on an empty GPU: Ollama keeps a
    model for minutes after its last use and, when two do not both fit, can load the
    next one partly onto the CPU -- slow, and not a fair test. Never raises: a
    failure only means the GPU is not cleared.
    """
    freed: list[str] = []
    try:
        response = await client.get(f"{settings.ollama_url}/api/ps", timeout=10.0)
        loaded = [str(m.get("name") or m.get("model") or "") for m in (response.json().get("models") or [])]
        for name in filter(None, loaded):
            # An empty request with keep_alive 0 is Ollama's documented unload.
            await client.post(
                f"{settings.ollama_url}/api/generate",
                json={"model": name, "keep_alive": 0}, timeout=30.0,
            )
            freed.append(name)
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.info("Could not free the GPU: %s", exc)
    return freed
