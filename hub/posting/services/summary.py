"""Compose's "Summarise this link": a briefing of an article, in a tone the operator picks.

The page is read first (``hub/core/article_text.py``); the model then writes
connected prose of at most ``MAX_CHARS`` characters, the way an aide briefs a CEO
or a politician -- never a list of highlights -- crediting the outlet "according
to ...". The curator writes its summaries to the same rules (its
``drafting.summary_system``); the two share no code, so keep them in step.

**What must hold is checked in code, not trusted to the prompt**: the credit is
there, there is no link, hashtag or list line, no number the article does not
give, and it fits. One correction round naming what was wrong, then a plain
refusal -- never a silent patch, because the operator edits and approves the
text, and a quietly "fixed" summary would hide what the model did.

Asked only when the button is pressed, never on a schedule, so a PC that is off
costs nothing until then. Nothing is saved: the page fills the message box, and
the tone is stored with the post (``options.summary_tone``) only when it is
created.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.core import tones as summary_tones
from hub.posting.models import ScheduledPost
from hub.posting.services import article_text, ollama

#: The operator's length, whatever the platforms: where one allows less
#: (Bluesky's 300) Compose offers to send it as a thread.
MAX_CHARS = 500
#: Earlier summaries in the same tone put in the prompt as the operator's voice.
EXAMPLE_POSTS = 20

SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string"},
        "text": {"type": "string"},
        "complete": {"type": "boolean"},
    },
    "required": ["text", "complete"],
}

_NUMBER = re.compile(r"\d[\d,.]*")
_LIST_LINE = re.compile(r"^\s*(?:[-*\u2022\u2013\u2014]|\d+[.)])\s", re.MULTILINE)
_HIGHLIGHTS = re.compile(r"\b(key (points|takeaways)|highlights)\s*:", re.IGNORECASE)


@dataclass
class Summary:
    text: str
    model: str
    tone: str
    outlet: str
    url: str


def credit_phrase(outlet: str) -> str:
    return f"according to {outlet}"


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _numbers(text: str) -> set[str]:
    return {n.rstrip(".,").replace(",", "") for n in _NUMBER.findall(text or "")} - {""}


def problems(text: str, outlet: str, source: str) -> list[str]:
    """Why ``text`` cannot be the summary, or nothing."""
    found = []
    text = (text or "").strip()
    if not text:
        return ["it was empty"]
    if _squash(credit_phrase(outlet)) not in _squash(text):
        found.append(f'it must say "{credit_phrase(outlet)}"')
    if re.search(r"https?://|www\.", text, re.IGNORECASE):
        found.append("it must not contain a link")
    if "#" in text:
        found.append("it must not contain hashtags")
    if _LIST_LINE.search(text) or _HIGHLIGHTS.search(text):
        found.append("it must be connected sentences, not a list of points")
    invented = sorted(_numbers(text) - _numbers(f"{source} {outlet}"))
    if invented:
        found.append(f"it gives numbers the article does not: {', '.join(invented)}")
    if len(text) > MAX_CHARS:
        found.append(f"it is {len(text)} characters; the limit is {MAX_CHARS}")
    return found


def system_prompt(outlet: str, tone: str, examples: list[str]) -> str:
    prompt = (
        "You brief a busy decision-maker on a news article, the way a trusted aide briefs a "
        "chief executive or a politician. Write connected prose: three to five sentences that "
        "flow into one another -- what happened, the context that explains it, and what it "
        "means or what comes next. It must read as a summary of the article, never as a list "
        "of highlights: no bullet points, no numbered points, no 'Key points' or 'Highlights', "
        "no fragments, no line breaks, no emoji, no hashtags, no link. Use only facts the "
        "article gives: never add a number, name, quote or claim that is not in it. Credit the "
        f'outlet with the exact words "{credit_phrase(outlet)}". At most {MAX_CHARS} '
        f"characters.\n\nTone: {summary_tones.instruction(tone)}\n\n"
        "Also say whether the text you were given is the complete article: complete is false "
        "when it is only the opening, a teaser, a summary card or a notice asking the reader to "
        "subscribe or sign in. Judge only whether the story itself is all there: page clutter, "
        "or an ending that points elsewhere ('To learn more, visit'), does not make it "
        'incomplete. Reply as JSON: {"headline": "...", "text": "...", "complete": true}.'
    )
    if examples:
        prompt += ("\n\nSummaries this account has posted in this tone -- match their voice:\n"
                   + "\n".join(f"- {e}" for e in examples))
    return prompt


async def examples(db: AsyncSession, tone: str) -> list[str]:
    """The most recent posts summarised in ``tone``, here or by the curator."""
    rows = (await db.execute(
        select(ScheduledPost.custom_text)
        .where(
            ScheduledPost.options["summary_tone"].as_string() == tone,
            ScheduledPost.status.in_(("pending", "processing", "posted", "partial")),
            ScheduledPost.custom_text.is_not(None),
        )
        .order_by(ScheduledPost.id.desc())
        .limit(EXAMPLE_POSTS)
    )).scalars().all()
    return [re.sub(r"\s+", " ", text).strip() for text in rows if text and text.strip()]


async def summarise(db: AsyncSession, url: str, tone: str | None, *, model: str | None,
                    transport=None) -> Summary:
    """The summary of the article at ``url``. Raises article_text.ArticleUnreadable,
    ollama.OllamaUnavailable, or ValueError when the model cannot keep to the rules."""
    tone = summary_tones.normalise(tone)
    if not ollama.configured():
        raise ollama.OllamaUnavailable("Ollama is not set up: set OLLAMA_URL to your PC's Ollama.")
    chosen = await ollama.pick_model(model, transport)
    article = await article_text.read(url, transport=transport)
    source = f"{article.title} {article.text}"
    messages = [
        {"role": "system", "content": system_prompt(article.outlet, tone, await examples(db, tone))},
        {"role": "user", "content": f"Title: {article.title or '(none)'}\nOutlet: {article.outlet}\n\n"
                                    f"The article:\n{article.text}"},
    ]
    # Lower than a rewrite's: a briefing keeps to the facts.
    reply = await ollama.chat_json(chosen, messages, SCHEMA, transport, temperature=0.4)
    # The model's doubt is a backstop for a teaser the code let through, and a
    # teaser is short. Past PAYWALL_TRUST, with no paywall sign found, it was
    # wrong: a small model called NASA's whole 5,000-character article partial.
    if reply.get("complete") is False and len(article.text) < article_text.PAYWALL_TRUST:
        raise article_text.ArticleUnreadable(
            "the model judged the text it was given to be only part of the article (a teaser or "
            "a paywall). Try a gift link, or write the summary yourself."
        )
    text = str(reply.get("text") or "").strip()
    wrong = problems(text, article.outlet, source)
    if wrong:
        messages += [
            {"role": "assistant", "content": text},
            {"role": "user", "content": "Fix this and answer again: " + "; ".join(wrong) + ". Same rules."},
        ]
        reply = await ollama.chat_json(chosen, messages, SCHEMA, transport, temperature=0.4)
        text = str(reply.get("text") or "").strip()
        wrong = problems(text, article.outlet, source)
        if wrong:
            raise ValueError(f"{chosen} could not keep to the rules ({'; '.join(wrong)}). "
                             "Try again, another tone or model -- or write it yourself.")
    return Summary(text=text, model=chosen, tone=tone, outlet=article.outlet, url=article.url)
