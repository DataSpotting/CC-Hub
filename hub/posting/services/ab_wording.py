"""Compose's "Write B for me": version B's wording, through the hub's one rewrite check.

The styles, the prompt, what B must keep and the one correction round are
``hub.core.ab_wording``'s, shared with the curator's wording tests. What is posting's own: the
platform's limit as its adapter counts it (graphemes on Bluesky, bytes on Threads), and the
model, picked from Ollama's list on the page (``ollama.pick_model``).
"""

from __future__ import annotations

from hub.core import ab_wording as core
from hub.core.ab_wording import SCHEMA, STYLES, label  # noqa: F401
from hub.posting.services import ollama
from hub.posting.services.platforms import registry


def _limit(platform: str | None):
    """(limit, how to count, the platform's name) for ``platform``, or nothing."""
    cls = registry.ADAPTERS.get(platform or "")
    if cls is None:
        return None, len, None
    adapter = cls({})
    return adapter.max_text_length, adapter.text_length, cls.display_name


def problems(original: str, rewrite: str, platform: str | None) -> list[str]:
    """Why ``rewrite`` cannot be version B, or nothing."""
    limit, length, name = _limit(platform)
    return core.problems(original, rewrite, limit, length=length, where=name)


async def rewrite(original: str, style: str, *, platform: str | None, model: str | None,
                  transport=None) -> tuple[str, str]:
    """(version B's text, the model that wrote it). Raises OllamaUnavailable or ValueError."""
    original = (original or "").strip()
    if not original:
        raise ValueError("Write the post first: the rewrite starts from it.")
    if style not in STYLES:
        raise ValueError("Pick how the wording should change.")
    chosen = await ollama.pick_model(model, transport)
    limit, length, name = _limit(platform)

    async def ask(messages):
        return await ollama.chat_json(chosen, messages, SCHEMA, transport)

    try:
        text = await core.rewrite(ask, original, style, limit, length=length, where=name)
    except core.RewriteRefused as exc:
        raise ValueError(f"{chosen} could not keep to the rules ({exc}). "
                         "Try again, another style, or another model -- or write B yourself.") from None
    return text, chosen
