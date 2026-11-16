"""Draft posts for high-scoring articles, for the operator to edit and approve.

The model writes only the words: one or two factual sentences that credit the
outlet ("..., according to Reuters.") and a headline. Everything else is
decided in code so it is predictable:

- **Hashtags and the Threads topic** come from the article's topic -- the kind
  of story it is -- and fall back to #News / "News".
- **The length budget** is the tightest platform whose link sits *in* the post
  (Bluesky counts it in full, Mastodon as 23), since on Facebook and Threads
  the link goes in the first comment and costs the post nothing.
- **The attribution is checked**, not trusted: a draft that does not say
  "according to <outlet>" is sent back once, and if it still does not, it is
  kept with a note for the operator to fix. Never patched in silently -- the
  operator's edits are what later drafts learn from.

A draft over the budget is kept, not truncated, with a note saying by how
much; cutting a sentence mid-way would put words in the outlet's mouth.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from curator import links, threads
from curator.collection import get_state, set_state
from curator.config import CuratorSettings
from curator.models import (
    EMAIL_SOURCE,
    Article,
    ArticleScore,
    PublishedPost,
    Source,
    Topic,
    post_kind,
)
from curator.private import refuse as refuse_private
from curator.scoring import (
    MAX_ARTICLE_CHARS,
    OllamaClient,
    OllamaError,
    OllamaUnavailable,
)
from curator.timeutils import utcnow

logger = logging.getLogger(__name__)

PLATFORM_RULES_KEY = "droplet_platforms"
#: Used until the droplet has been asked, or when it cannot be reached. The
#: droplet's own answer wins: it knows each platform's real limit.
FALLBACK_LIMITS: dict[str, int | None] = {
    "bluesky": 300,
    "mastodon": 500,
    "facebook": None,
    "threads": 500,
    "reddit": 40_000,
    "instagram": 2_200,
}
#: Mastodon counts every link as this many characters, whatever its length.
MASTODON_LINK_COST = 23
#: The blank line between the text and an in-post link.
LINK_SEPARATOR = 2
#: What the model is told to aim under, when no platform caps the text.
UNCAPPED_TARGET = 400
FALLBACK_TAG = "News"
FALLBACK_TOPIC = "News"
EXAMPLE_POSTS = 3
#: Characters a summary leaves for the operator's commentary after it; a
#: post that runs over becomes a thread where a platform threads.
COMMENTARY_ROOM = 100
MIN_SUMMARY = 120


# --- tags and topic ------------------------------------------------------------


def draft_client(client, settings: CuratorSettings) -> OllamaClient:
    """The Ollama client that writes drafts: ``DRAFT_MODEL``, else ``OLLAMA_MODEL``.

    Scoring and the topic naming stay on ``OLLAMA_MODEL`` (the operator's choice:
    one model per score, no second opinion), so only the words come from here.
    """
    model = (settings.draft_model or "").strip()
    return OllamaClient(client, settings.model_copy(update={"ollama_model": model}) if model else settings)


def _tag(raw: str) -> str:
    """"Foreign Affairs" -> "ForeignAffairs": a hashtag cannot hold a space."""
    words = re.split(r"[^0-9A-Za-z]+", raw or "")
    return "".join(w[:1].upper() + w[1:] for w in words if w)


def post_tags(topic: Topic | None) -> tuple[list[str], str]:
    """The hashtags and Threads topic for a story, from what kind of story it is."""
    if topic is None:
        return [FALLBACK_TAG], FALLBACK_TOPIC
    tags = [t for t in (_tag(str(h)) for h in topic.hashtags or []) if t]
    if not tags:
        tags = [t for t in (_tag(topic.category or ""), _tag(topic.name)) if t]
    seen: list[str] = []
    for tag in tags:
        if tag.lower() not in {s.lower() for s in seen}:
            seen.append(tag)
    threads_topic = (topic.threads_topic or topic.category or "").strip() or FALLBACK_TOPIC
    return seen[:3] or [FALLBACK_TAG], threads_topic[:100]


# --- platforms and the length budget --------------------------------------------


@dataclass
class PlatformRule:
    name: str
    limit: int | None
    link_placement: str  # "post", "comment" or "card"
    #: Posts a long text as a thread of replies (the droplet says which).
    threads: bool = False


async def platform_rules(
    session: AsyncSession,
    settings: CuratorSettings,
    fetched: dict[str, Any] | None = None,
) -> dict[str, PlatformRule]:
    """Each platform's limit and link placement, as this curator will send them.

    ``fetched`` is a fresh answer from the droplet's /platforms, cached for
    next time; without one the cache is used, and without that the fallback.
    Link placement is the curator's own setting (LINK_IN_COMMENT_PLATFORMS),
    which the droplet honours per post.
    """
    if fetched and isinstance(fetched.get("platforms"), list):
        await set_state(session, PLATFORM_RULES_KEY, {"platforms": fetched["platforms"]})
        await session.commit()
        known = fetched["platforms"]
    else:
        known = (await get_state(session, PLATFORM_RULES_KEY)).get("platforms") or []

    limits: dict[str, int | None] = dict(FALLBACK_LIMITS)
    comment_capable = {"facebook", "threads"}
    # Only what the droplet says: an older droplet, or rules cached before it
    # learnt cards, would put the link in the text and count it there.
    card_capable: set[str] = set()
    thread_capable: set[str] = set()
    for item in known:
        if isinstance(item, dict) and item.get("name"):
            limits[item["name"]] = item.get("max_text_length")
            if item.get("supports_link_comment") is False:
                comment_capable.discard(item["name"])
            elif item.get("supports_link_comment"):
                comment_capable.add(item["name"])
            if item.get("supports_link_card"):
                card_capable.add(item["name"])
            if item.get("supports_threads"):
                thread_capable.add(item["name"])

    rules = {}
    for name, limit in limits.items():
        if name in settings.comment_link_platforms and name in comment_capable:
            placement = "comment"
        elif name in settings.card_link_platforms and name in card_capable:
            placement = "card"
        else:
            placement = "post"
        rules[name] = PlatformRule(name, limit, placement, threads=name in thread_capable)
    return rules


def link_cost(name: str, link: str, rule: PlatformRule) -> int:
    """Characters the link takes from this platform's post text."""
    if rule.link_placement != "post":
        return 0
    link_len = MASTODON_LINK_COST if name == "mastodon" else len(link)
    return link_len + LINK_SEPARATOR


def text_budget(link: str, platforms: list[str], rules: dict[str, PlatformRule]) -> int:
    """The longest the post text may be for all of these platforms to take it.

    Hashtags are not counted: the droplet fits as many as each platform has
    room for after the text, so a tight post simply carries fewer.
    """
    budgets = []
    for name in platforms:
        rule = rules.get(name)
        if rule is None or rule.limit is None:
            continue
        budgets.append(rule.limit - link_cost(name, link, rule))
    return max(min(budgets), 60) if budgets else UNCAPPED_TARGET


def platform_options(platforms: list[str], rules: dict[str, PlatformRule]) -> dict[str, dict]:
    """The per-platform options sent with a post: where its link goes."""
    return {
        name: {"link_placement": rules[name].link_placement} if name in rules else {}
        for name in platforms
    }


# --- the model ---------------------------------------------------------------


REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "text": {"type": "string"},
    },
    "required": ["headline", "text"],
}


@dataclass
class DraftReply:
    headline: str
    text: str


def attribution_phrase(credit: str) -> str:
    return f"according to {credit}"


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def draft_problems(reply: DraftReply, credit: str, budget: int) -> list[str]:
    """What is wrong with a draft, in words the model (and operator) can act on."""
    problems = []
    if not reply.text.strip():
        problems.append("The text is empty.")
    if _squash(attribution_phrase(credit)) not in _squash(reply.text):
        problems.append(f'It must say "{attribution_phrase(credit)}".')
    if re.search(r"https?://|www\.", reply.text, re.IGNORECASE):
        problems.append("It must not contain a link; the link is added separately.")
    if "#" in reply.text:
        problems.append("It must not contain hashtags; they are added separately.")
    if len(reply.text) > budget:
        problems.append(f"It is {len(reply.text)} characters; the limit is {budget}.")
    return problems


def parse_draft(raw: str) -> DraftReply | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    text = str(data.get("text") or "").strip()
    headline = str(data.get("headline") or "").strip()
    if not text:
        return None
    return DraftReply(headline=headline[:280], text=text[:2_000])


async def approved_examples(session: AsyncSession, kind: str = "article") -> list[str]:
    """Recent posts as the operator approved them -- their edits are their voice.

    Only posts of the same kind: a summary with commentary is longer and says
    what the operator thinks, which an article post must not learn to do.
    """
    same_kind = (
        or_(PublishedPost.kind.is_(None), PublishedPost.kind == "article")
        if kind == "article"
        else PublishedPost.kind == kind
    )
    rows = (
        await session.scalars(
            select(PublishedPost.text)
            .where(
                PublishedPost.status.in_(("scheduled", "queued", "posted", "partial")),
                PublishedPost.text.is_not(None),
                same_kind,
            )
            .order_by(PublishedPost.approved_at.desc(), PublishedPost.id.desc())
            .limit(EXAMPLE_POSTS)
        )
    ).all()
    return [threads.plain(text) for text in rows if text]


def build_messages(
    article: Article, credit: str, budget: int, examples: list[str], kind: str = "article"
) -> list[dict]:
    if kind == "summary":
        system = (
            "You summarise a news story for a social media post. In two or three "
            "plain, factual sentences say what happened and why it matters -- no "
            "opinion, no hype, no emoji, no hashtags, no link: the account's editor "
            "adds their own commentary after your summary. Credit the outlet with the "
            f'exact words "{attribution_phrase(credit)}". Keep the text under {budget} '
            "characters. Also give a short headline (under 100 characters). Answer in JSON."
        )
    else:
        system = (
            "You write short social media posts that share a news story. Write one or "
            "two plain, factual sentences saying what happened -- no opinion, no hype, "
            "no emoji, no hashtags, no link. The post must credit the outlet with the "
            f'exact words "{attribution_phrase(credit)}". Keep the text under {budget} '
            "characters. Also give a short headline (under 100 characters). Answer in JSON."
        )
    if examples:
        system += (
            "\n\nPosts this account has published, as its editor approved them -- "
            "match their tone and length:\n" + "\n".join(f"- {e}" for e in examples)
        )
    body = article.summary or article.content or ""
    user = (
        f"Title: {article.title}\n"
        f"Outlet: {credit}\n"
        f"Summary: {body[:MAX_ARTICLE_CHARS] or '(none)'}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def write_draft(
    ollama: OllamaClient, article: Article, credit: str, budget: int, examples: list[str],
    kind: str = "article",
) -> tuple[DraftReply | None, list[str]]:
    """The model's draft and whatever is still wrong with it after one retry."""
    messages = build_messages(article, credit, budget, examples, kind)
    reply = parse_draft(await ollama.chat(messages, REPLY_SCHEMA))
    if reply is None:
        return None, ["The model's reply was not usable."]
    problems = draft_problems(reply, credit, budget)
    if not problems:
        return reply, []

    # One correction round: say exactly what is wrong. A second miss is left
    # for the operator rather than argued with.
    messages += [
        {"role": "assistant", "content": json.dumps({"headline": reply.headline,
                                                     "text": reply.text})},
        {"role": "user", "content": "Fix this and answer again: " + " ".join(problems)},
    ]
    try:
        retry = parse_draft(await ollama.chat(messages, REPLY_SCHEMA))
    except (OllamaError, OllamaUnavailable) as exc:
        # The first answer is still a draft; losing it to a failed second
        # call would leave the operator nothing to fix.
        logger.info("The correction round failed (%s); keeping the first draft.", exc)
        return reply, problems
    if retry is None:
        return reply, problems
    return retry, draft_problems(retry, credit, budget)


# --- creating drafts -------------------------------------------------------------


@dataclass
class DraftReport:
    drafted: int = 0
    flagged: int = 0
    failed: int = 0
    stopped: str | None = None
    titles: list[str] = field(default_factory=list)
    #: Why the stage did nothing at all: switched off, or Ollama not answering.
    skipped: str | None = None


async def articles_to_draft(
    session: AsyncSession, threshold: float, limit: int
) -> list[Article]:
    """Scored at or above the threshold, not yet drafted, newest first."""
    already = select(PublishedPost.article_id).where(PublishedPost.article_id.is_not(None))
    return list(
        (
            await session.scalars(
                select(Article)
                .join(ArticleScore, ArticleScore.article_id == Article.id)
                .join(Source, Source.id == Article.source_id)
                .where(
                    ArticleScore.combined_score >= threshold,
                    Article.duplicate_of_id.is_(None),
                    Article.id.not_in(already),
                    # Belt and braces: an email source is never scored, but
                    # nothing private may ever reach the draft stage.
                    Source.source_type != EMAIL_SOURCE,
                )
                .order_by(Article.fetched_at.desc(), Article.id.desc())
                .limit(limit)
            )
        )
        .unique()
        .all()
    )


@dataclass
class DraftPrep:
    kind: str
    platforms: list[str]
    credit: str
    link: str
    link_note: str | None
    budget: int


async def prepare_draft(
    http_client,
    settings: CuratorSettings,
    article: Article,
    rules: dict[str, PlatformRule],
    *,
    post: PublishedPost | None = None,
    kind: str | None = None,
    resolve_link: bool = True,
) -> DraftPrep:
    """Everything a draft is written *to*: its kind, platforms, link and length
    budget. Shared by writing a draft and by trying other models on one, so the
    two cannot drift apart. ``resolve_link=False`` (a trial) never goes to the
    network for the article's own address."""
    refuse_private(article)
    kind = kind or (post_kind(post) if post is not None else "article")
    if kind not in ("article", "summary"):
        raise ValueError(f"The model does not draft {kind!r} posts.")
    platforms = list(post.platforms or {}) if post and post.platforms else settings.default_platforms
    credit = article.source.credit
    link = (post.link if post is not None else None) or article.url
    link_note = None
    if resolve_link and kind == "article" and links.is_google_news(link):
        # A post must link to the article, not to Google's page for it.
        resolved = await links.resolve(http_client, link)
        if resolved:
            link = resolved
        else:
            link_note = links.NEEDS_LINK_NOTE
    if kind == "summary":
        # No link to make room for, but the operator's commentary follows.
        budget = max(text_budget("", platforms, rules) - COMMENTARY_ROOM, MIN_SUMMARY)
    else:
        budget = text_budget(link, platforms, rules)
    return DraftPrep(kind, platforms, credit, link, link_note, budget)


@dataclass
class Trial:
    model: str
    headline: str | None
    text: str
    problems: list[str]
    budget: int
    seconds: float


async def trial_draft(
    session: AsyncSession,
    ollama: OllamaClient,
    settings: CuratorSettings,
    article: Article,
    post: PublishedPost,
    rules: dict[str, PlatformRule],
) -> Trial:
    """How ``ollama``'s model would write this draft. Writes nothing: not the
    post, not its ``model_version``. Same prompt, examples and checks as the real
    draft."""
    started = time.monotonic()
    prep = await prepare_draft(ollama.client, settings, article, rules, post=post, resolve_link=False)
    examples = await approved_examples(session, prep.kind)
    reply, problems = await write_draft(ollama, article, prep.credit, prep.budget, examples, prep.kind)
    return Trial(
        model=ollama.model,
        headline=reply.headline if reply else None,
        text=reply.text if reply else "",
        problems=problems,
        budget=prep.budget,
        seconds=time.monotonic() - started,
    )


async def draft_for_article(
    session: AsyncSession,
    ollama: OllamaClient,
    settings: CuratorSettings,
    article: Article,
    rules: dict[str, PlatformRule],
    *,
    post: PublishedPost | None = None,
    kind: str | None = None,
    now: datetime | None = None,
) -> PublishedPost:
    """Write (or rewrite) the draft for one article. Commits.

    ``kind`` is "article" or "summary"; a rewrite keeps the post's own. Raises
    OllamaUnavailable/OllamaError; the caller decides whether that stops a
    batch.
    """
    prep = await prepare_draft(getattr(ollama, "client", None), settings, article, rules, post=post, kind=kind)
    kind, platforms, credit, link, link_note, budget = (
        prep.kind, prep.platforms, prep.credit, prep.link, prep.link_note, prep.budget,
    )
    examples = await approved_examples(session, kind)
    reply, problems = await write_draft(ollama, article, credit, budget, examples, kind)
    if link_note:
        problems = [link_note, *problems]

    if post is None:
        post = _new_post(article, platforms, rules)
        session.add(post)
    post.kind = kind
    post.status = "draft"
    post.link = link if link != article.url else post.link
    if reply is not None or not post.text:
        post.headline = reply.headline if reply else None
        post.body = reply.text if reply else None
        post.text = reply.text if reply else ""
        post.model_version = ollama.model
    # Else a redraft whose reply was unusable: the draft as it stood is kept,
    # with the note, rather than replaced by nothing.
    post.draft_note = " ".join(problems)[:500] or None
    post.created_at = post.created_at or (now or utcnow())
    await session.commit()
    return post


def _new_post(article: Article, platforms: list[str], rules: dict[str, PlatformRule]) -> PublishedPost:
    refuse_private(article)
    hashtags, topic = post_tags(article.topic)
    return PublishedPost(
        article_id=article.id,
        idempotency_key=uuid.uuid4().hex,
        platforms=platform_options(platforms, rules),
        hashtags=hashtags,
        topic=topic,
    )


async def blank_post(
    session: AsyncSession,
    settings: CuratorSettings,
    article: Article,
    rules: dict[str, PlatformRule],
    *,
    now: datetime | None = None,
) -> PublishedPost:
    """A draft for the operator's own commentary on a story: no model, no link.

    Still a post about the article, so its numbers come back to that story,
    and sending it asks for the story's rating first. Commits.
    """
    refuse_private(article)
    post = _new_post(article, settings.default_platforms, rules)
    post.kind = "commentary"
    post.status = "draft"
    post.text = ""
    post.created_at = now or utcnow()
    session.add(post)
    await session.commit()
    return post


async def draft_pending(
    session: AsyncSession,
    ollama: OllamaClient,
    settings: CuratorSettings,
    rules: dict[str, PlatformRule],
    *,
    limit: int | None = None,
) -> DraftReport:
    report = DraftReport()
    limit = settings.drafts_per_cycle if limit is None else limit
    if limit <= 0:
        report.skipped = "Drafting is off (DRAFTS_PER_CYCLE=0)."
        return report
    for article in await articles_to_draft(session, settings.suggest_threshold, limit):
        try:
            post = await draft_for_article(session, ollama, settings, article, rules)
        except OllamaUnavailable as exc:
            report.stopped = str(exc)
            break
        except OllamaError as exc:
            report.failed += 1
            logger.warning("Drafting article %s failed: %s", article.id, exc)
            continue
        report.drafted += 1
        report.titles.append(article.title)
        if post.draft_note:
            report.flagged += 1
    return report
