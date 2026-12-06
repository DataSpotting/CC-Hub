"""Posting's binding of the hub's Ollama client (``hub.core.ollama``).

Used only when the operator presses a button (A/B wording, meme ideas, "Summarise this link"):
nothing here runs on a schedule, so a PC that is off costs nothing until then, and then says so
at once (the core's short connect timeout). Everything that writes uses ``DRAFT_MODEL``
(``settings.writing_model``; blank is ``OLLAMA_MODEL``), as the curator's drafts do, unless the
operator picks a model by name. Every failure here is one ``OllamaUnavailable`` with a plain
message, which the routes show as it is. Model output is untrusted text: callers check it, and
pages put it in only through ``textContent`` or Jinja's escaping.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from hub.core import ollama as core
from hub.core.ollama import MAX_REPLY_TOKENS, OllamaUnavailable, context_for  # noqa: F401
from hub.posting.config import settings


def configured() -> bool:
    return core.configured(settings)


def _client(timeout: float | None = None, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The connection the core client asks through; each call sets its own timeouts. A
    function so tests can route it through a fake transport."""
    return httpx.AsyncClient(timeout=timeout or settings.ollama_timeout_seconds, transport=transport)


def _not_set_up() -> OllamaUnavailable:
    return OllamaUnavailable("Ollama is not set up: set OLLAMA_URL to your PC's Ollama.")


async def models(transport: httpx.AsyncBaseTransport | None = None) -> list[str]:
    """The chat models Ollama has installed (embedding models left out)."""
    if not configured():
        raise _not_set_up()
    async with _client(None, transport) as client:
        return [m.name for m in await core.installed_models(client, settings)]


async def pick_model(wanted: str | None, transport=None) -> str:
    """``wanted`` if Ollama has it, else the writing model, else the first installed."""
    installed = await models(transport)
    if not installed:
        raise OllamaUnavailable("Ollama has no models installed: `ollama pull` one on the PC.")
    if wanted:
        # A model picked by name is that model or an error, never quietly another.
        if wanted in installed:
            return wanted
        raise OllamaUnavailable(f"Ollama does not have {wanted!r}. Pick one it lists.")
    if settings.writing_model in installed:
        return settings.writing_model
    return installed[0]


async def chat_json(model: str, messages: list[dict[str, str]], schema: dict[str, Any],
                    transport: httpx.AsyncBaseTransport | None = None, *,
                    temperature: float = 0.8) -> dict[str, Any]:
    """One chat turn asked for JSON in ``schema``; the reply parsed, or OllamaUnavailable. A
    long prompt asks for a context window that fits it, as the curator's drafts do."""
    if not configured():
        raise _not_set_up()
    async with _client(None, transport) as client:
        chat = core.OllamaClient(client, settings, model=model, temperature=temperature,
                                 fit_context=True)
        try:
            content = await chat.chat(messages, schema)
        except core.OllamaError as exc:
            raise OllamaUnavailable(str(exc)) from exc
    try:
        reply = json.loads(content)
    except ValueError as exc:
        raise OllamaUnavailable("The model's answer was not the JSON asked for. Try again or another model.") from exc
    if not isinstance(reply, dict):
        raise OllamaUnavailable("The model's answer was not the JSON asked for. Try again or another model.")
    return reply
