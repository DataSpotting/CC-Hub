"""Version B's wording for an A/B test, written by a model on the operator's PC.

The operator picks a style (``STYLES``) and the model rewrites only the wording.
What must not change is checked in code, not trusted to the prompt: every
address, ``[link n]`` marker, hashtag, @mention and number in the original is
still there, and the text fits the platform. One correction round, then the
operator is told why -- the text is never patched up silently, because the
operator edits and approves B, and a quietly "fixed" rewrite would hide what the
model did. The style goes into B's description, so tests can be pooled by it
("questions beat statements on Bluesky").
"""

from __future__ import annotations

import re

from hub.posting.services import ollama
from hub.posting.services.platforms import registry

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


def label(style: str) -> str:
    return STYLES[style][0] if style in STYLES else style


def _kept(original: str) -> dict[str, list[str]]:
    return {
        "links": _URL.findall(original),
        "link markers": [m.lower().replace(" ", "") for m in _MARKER.findall(original)],
        "hashtags": _TAG.findall(original),
        "mentions": _MENTION.findall(original),
        "numbers": [n.rstrip(".,") for n in _NUMBER.findall(original)],
    }


def problems(original: str, rewrite: str, platform: str | None) -> list[str]:
    """Why ``rewrite`` cannot be version B, or nothing."""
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
    cls = registry.ADAPTERS.get(platform or "")
    if cls is not None:
        adapter = cls({})
        limit = adapter.max_text_length
        if limit and adapter.text_length(text) > limit:
            found.append(f"it is longer than {cls.display_name}'s {limit} characters")
    return found


def _messages(original: str, style: str, platform: str | None) -> list[dict[str, str]]:
    cls = registry.ADAPTERS.get(platform or "")
    limit = getattr(cls({}), "max_text_length", None) if cls else None
    rules = (
        "You rewrite one social media post for an A/B test. Change only the wording, in the way asked. "
        "Keep every fact, name and number. Keep every web address, every [link 1]-style marker, every "
        "#hashtag and every @mention exactly as written. Do not add emojis, hashtags, links or claims "
        "that are not in the original. Reply as JSON: {\"text\": \"the rewritten post\"}."
    )
    if limit:
        rules += f" The post must be at most {limit} characters."
    return [
        {"role": "system", "content": rules},
        {"role": "user", "content": f"How to change it: {STYLES[style][1]}\n\nThe post:\n{original}"},
    ]


async def rewrite(original: str, style: str, *, platform: str | None, model: str | None,
                  transport=None) -> tuple[str, str]:
    """(version B's text, the model that wrote it). Raises OllamaUnavailable or ValueError."""
    original = (original or "").strip()
    if not original:
        raise ValueError("Write the post first: the rewrite starts from it.")
    if style not in STYLES:
        raise ValueError("Pick how the wording should change.")
    chosen = await ollama.pick_model(model, transport)
    messages = _messages(original, style, platform)
    reply = await ollama.chat_json(chosen, messages, SCHEMA, transport)
    text = str(reply.get("text") or "").strip()
    wrong = problems(original, text, platform)
    if wrong:
        # One correction round, saying exactly what was wrong.
        messages += [
            {"role": "assistant", "content": text},
            {"role": "user", "content": "Try again: " + "; ".join(wrong) + ". Same rules."},
        ]
        reply = await ollama.chat_json(chosen, messages, SCHEMA, transport)
        text = str(reply.get("text") or "").strip()
        wrong = problems(original, text, platform)
        if wrong:
            raise ValueError(f"{chosen} could not keep to the rules ({'; '.join(wrong)}). "
                             "Try again, another style, or another model -- or write B yourself.")
    return text, chosen
