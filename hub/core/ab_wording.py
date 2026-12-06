"""Version B's wording for an A/B test, written by a model on the operator's PC.

Both parts make wording tests -- the curator from a draft (``curator/ab.py``), posting from
Compose's "Write B for me" (``services/ab_wording.py``) -- and each had a copy of this until
phase 5. The operator picks a style (``STYLES``) and the model rewrites only the wording. What
must not change is checked in code, not trusted to the prompt: every address, ``[link n]``
marker, hashtag, @mention and number in the original is still there, and the text fits the
platform. One correction round naming what was wrong, then a refusal -- never patched up
silently, because the operator edits and approves B, and a quietly "fixed" rewrite would hide
what the model did. The style goes into B's description, so tests can be pooled by it
("questions beat statements on Bluesky"); keep the keys, they are stored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

STYLES: dict[str, tuple[str, str]] = {
    # key: (label shown, instruction to the model)
    "hook": ("A stronger first line", "Open with a stronger first line that makes someone stop scrolling."),
    "question": ("As a question", "Turn it into a question the reader wants answered."),
    "shorter": ("Shorter", "Make it noticeably shorter: keep only what matters."),
    "plain": ("Plainer words", "Use plainer, everyday words and shorter sentences."),
    "number": ("Lead with the number", "Lead with the most striking number or fact in it."),
    "personal": ("More personal", "Make it more personal and direct, speaking to the reader as 'you'."),
    "urgent": ("More urgent", "Make it feel more urgent and immediate, without exaggerating."),
}

_URL = re.compile(r"https?://\S+")
_MARKER = re.compile(r"\[\s*link(?:\s*\d{1,2})?\s*\]", re.IGNORECASE)
_TAG = re.compile(r"(?<!\w)#\w+")
_MENTION = re.compile(r"(?<!\w)@[\w.]+")
_NUMBER = re.compile(r"\d[\d,.]*%?")

SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


class RewriteRefused(ValueError):
    """The model could not keep to the rules, twice. ``problems`` says how."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def label(style: str) -> str:
    return STYLES[style][0] if style in STYLES else style


def _kept(text: str) -> dict[str, list[str]]:
    return {
        "links": _URL.findall(text),
        "link markers": [m.lower().replace(" ", "") for m in _MARKER.findall(text)],
        "hashtags": _TAG.findall(text),
        "mentions": _MENTION.findall(text),
        "numbers": [n.rstrip(".,") for n in _NUMBER.findall(text)],
    }


def problems(original: str, rewrite: str, limit: int | None = None, *,
             length: Callable[[str], int] = len, where: str | None = None) -> list[str]:
    """Why ``rewrite`` cannot be version B, or nothing. ``limit`` is the platform's, counted
    by ``length`` (graphemes on Bluesky); ``where`` names the platform in the message."""
    text = (rewrite or "").strip()
    if not text:
        return ["it was empty"]
    if text == original.strip():
        return ["it was the same as A"]
    found = []
    now = _kept(text)
    for what, items in _kept(original).items():
        missing = [i for i in dict.fromkeys(items) if i not in now[what]]
        if missing:
            found.append(f"it dropped {what} {', '.join(missing)}")
    if limit and length(text) > limit:
        whose = f"{where}'s " if where else ""
        found.append(f"it is longer than {whose}{limit} characters")
    return found


def messages(original: str, style: str, limit: int | None) -> list[dict[str, str]]:
    rules = (
        "You rewrite one social media post for an A/B test. Change only the wording, in the way asked. "
        "Keep every fact, name and number, and any attribution to an outlet. Keep every web address, every "
        "[link 1]-style marker, every #hashtag and every @mention exactly as written. Do not add emojis, "
        "hashtags, links or claims that are not in the original. Reply as JSON: {\"text\": \"the rewritten post\"}."
    )
    if limit:
        rules += f" The post must be at most {limit} characters."
    return [
        {"role": "system", "content": rules},
        {"role": "user", "content": f"How to change it: {STYLES[style][1]}\n\nThe post:\n{original}"},
    ]


def _text_of(reply: str | dict[str, Any]) -> str:
    if isinstance(reply, str):
        try:
            reply = json.loads(reply)
        except ValueError:
            return ""
    return str(reply.get("text") or "").strip() if isinstance(reply, dict) else ""


async def rewrite(ask: Callable[[list[dict[str, str]]], Awaitable[str | dict[str, Any]]],
                  original: str, style: str, limit: int | None = None, *,
                  length: Callable[[str], int] = len, where: str | None = None) -> str:
    """Version B's text. ``ask`` sends the messages to the chosen model and returns its reply
    (the raw JSON text, or it parsed). Raises ValueError for a style it does not know, and
    RewriteRefused when the model could not keep to the rules after one correction."""
    if style not in STYLES:
        raise ValueError("Pick how the wording should change.")
    asked = messages(original, style, limit)
    wrong: list[str] = []
    for attempt in (1, 2):
        reply = await ask(asked)
        text = _text_of(reply)
        wrong = problems(original, text, limit, length=length, where=where)
        if not wrong:
            return text
        if attempt == 1:
            # One correction round, naming exactly what was wrong; never patched in code.
            raw = reply if isinstance(reply, str) else json.dumps(reply)
            asked += [{"role": "assistant", "content": raw},
                      {"role": "user", "content": "Try again: " + "; ".join(wrong) + ". Same rules."}]
    raise RewriteRefused(wrong)
