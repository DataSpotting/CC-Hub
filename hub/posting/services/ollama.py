"""The one place this app talks to Ollama, on the operator's PC.

Used only when the operator presses a button (A/B wording, meme ideas): nothing
here runs on a schedule, so a PC that is off costs nothing until then, and then
says so at once. Model output is untrusted text: callers check it, and pages put
it in only through ``textContent`` or Jinja's escaping.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from hub.posting.config import settings

#: Ollama generates without end by default; a model drifting inside a JSON schema
#: then ran to the read timeout (the curator's lesson).
MAX_REPLY_TOKENS = 600


class OllamaUnavailable(RuntimeError):
    """Ollama is off, unreachable, or answered something unusable -- said plainly."""


def configured() -> bool:
    return bool(settings.ollama_url.strip())


def _client(timeout: float | None = None, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    read = timeout or settings.ollama_timeout_seconds
    return httpx.AsyncClient(
        base_url=settings.ollama_url.strip().rstrip("/"),
        timeout=httpx.Timeout(read, connect=min(settings.ollama_connect_seconds, read)),
        transport=transport,
    )


def _down(exc: Exception) -> OllamaUnavailable:
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return OllamaUnavailable(
            f"Ollama at {settings.ollama_url} is not answering. Is the PC on, with Ollama running?"
        )
    if isinstance(exc, httpx.ReadTimeout):
        return OllamaUnavailable("Ollama took too long to answer. Try again, or pick a smaller model.")
    return OllamaUnavailable(f"Ollama could not be asked: {type(exc).__name__}: {exc}")


async def models(transport: httpx.AsyncBaseTransport | None = None) -> list[str]:
    """The chat models Ollama has installed (embedding models left out)."""
    if not configured():
        raise OllamaUnavailable("Ollama is not set up: set OLLAMA_URL to your PC's Ollama.")
    try:
        async with _client(5.0, transport) as client:
            answer = await client.get("/api/tags")
            answer.raise_for_status()
            listed = answer.json().get("models") or []
    except (httpx.HTTPError, ValueError) as exc:
        raise _down(exc) from exc
    names = []
    for entry in listed:
        name = str((entry or {}).get("name") or "")
        families = " ".join((entry.get("details") or {}).get("families") or []).lower()
        if name and "embed" not in name.lower() and "bert" not in families:
            names.append(name)
    return sorted(names)


async def pick_model(wanted: str | None, transport=None) -> str:
    """``wanted`` if Ollama has it, else the configured one, else the first installed."""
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


#: Ollama's own context window is small (2048 tokens in older versions) and it
#: cuts a longer prompt silently, from the start -- the instructions first. A
#: summary carries the article and up to 20 examples, so a long prompt asks for a
#: window that fits it (the curator's ``scoring.context_for``).
DEFAULT_CONTEXT = 2048
MAX_CONTEXT = 32_768


def context_for(messages: list[dict[str, str]]) -> int | None:
    """The context window a prompt needs, or None when Ollama's default fits it.
    About three characters a token, which overestimates for English, plus the reply."""
    needed = sum(len(str(m.get("content") or "")) for m in messages) // 3 + MAX_REPLY_TOKENS
    if needed <= DEFAULT_CONTEXT:
        return None
    size = 4096
    while size < needed and size < MAX_CONTEXT:
        size *= 2
    return size


async def chat_json(model: str, messages: list[dict[str, str]], schema: dict[str, Any],
                    transport: httpx.AsyncBaseTransport | None = None, *,
                    temperature: float = 0.8) -> dict[str, Any]:
    """One chat turn asked for JSON in ``schema``; the reply parsed, or OllamaUnavailable."""
    options: dict[str, Any] = {"num_predict": MAX_REPLY_TOKENS, "temperature": temperature}
    if ctx := context_for(messages):
        options["num_ctx"] = ctx
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "format": schema,
        "options": options,
    }
    try:
        async with _client(None, transport) as client:
            answer = await client.post("/api/chat", json=body)
            answer.raise_for_status()
            content = (answer.json().get("message") or {}).get("content") or ""
    except (httpx.HTTPError, ValueError) as exc:
        raise _down(exc) from exc
    try:
        reply = json.loads(content)
    except ValueError as exc:
        raise OllamaUnavailable("The model's answer was not the JSON asked for. Try again or another model.") from exc
    if not isinstance(reply, dict):
        raise OllamaUnavailable("The model's answer was not the JSON asked for. Try again or another model.")
    return reply
