"""The one Ollama client in the hub, on the operator's PC.

Ollama runs on the PC's GPU (``OLLAMA_URL``), reached from the home server over the network.
Every part asks it through here: the curator's scoring, drafts, summaries, Try a model and topic
naming; posting's A/B wording, meme ideas and summaries. This was the curator's client; posting's
own copy (``services/ollama.py``) became a binding of it in phase 5, so the lessons the curator
learnt hold everywhere:

- **A PC that is off fails fast** (``CONNECT_SECONDS``): it never refuses a connection, so the
  whole ``OLLAMA_TIMEOUT_SECONDS`` as the connect timeout made every call wait two minutes to
  learn nothing. Only the answer gets the long timeout.
- **Every chat sends ``num_predict``** (``MAX_REPLY_TOKENS``): Ollama generates without end by
  default, and a model drifting inside a JSON schema then ran to the read timeout.
- **A long prompt asks for a context window that fits** (``context_for``, ``fit_context``):
  Ollama cuts a longer prompt silently, from the start. Never for scoring, which stays
  repeatable (a different window reloads the model).
- **Lists leave out embedding models**, which cannot write; ``free_gpu`` unloads what is loaded.

Every function takes the part's settings (anything with ``ollama_url``, ``ollama_model`` and
``ollama_timeout_seconds``): one ``.env``, but tests pin their own. Model output is untrusted
text: callers check it, and pages put it in only through ``textContent`` or Jinja's escaping.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)


class OllamaSettings(Protocol):
    ollama_url: str
    ollama_model: str
    ollama_timeout_seconds: float


def base_url(settings: OllamaSettings) -> str:
    return (settings.ollama_url or "").strip().rstrip("/")


def configured(settings: OllamaSettings) -> bool:
    return bool(base_url(settings))


# --- Chat ----------------------------------------------------------------------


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
CONNECT_SECONDS = 10.0
#: The most tokens a reply may run to. Every reply here is a small JSON object
#: (a score with its reasoning, a headline and a post), well under this. Without
#: a cap Ollama's default is to generate without end, and a model that drifts
#: inside a JSON schema -- whitespace, a run-on string -- then never stops and
#: every call ends in a read timeout instead of an unusable reply.
MAX_REPLY_TOKENS = 1024


def ollama_timeout(settings: OllamaSettings) -> httpx.Timeout:
    """A short wait to connect, the full ``OLLAMA_TIMEOUT_SECONDS`` for the answer."""
    total = settings.ollama_timeout_seconds
    return httpx.Timeout(total, connect=min(CONNECT_SECONDS, total))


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
    """Chat with one model. ``model`` defaults to ``OLLAMA_MODEL`` (scoring's)."""

    def __init__(self, client: httpx.AsyncClient, settings: OllamaSettings, *,
                 model: str | None = None, temperature: float = 0,
                 fit_context: bool = False) -> None:
        self.client = client
        self.settings = settings
        self.url = f"{base_url(settings)}/api/chat"
        self.model = model or settings.ollama_model
        self.timeout = ollama_timeout(settings)
        #: Scoring is a judgement, not creative writing: the same article should get the same
        #: score twice, so 0 unless a caller asks for more.
        self.temperature = temperature
        #: Ask for a context window that fits a long prompt (drafting only).
        self.fit_context = fit_context

    async def chat(self, messages: list[dict], schema: dict) -> str:
        """The reply's text. Raises OllamaUnavailable (off, or the model not pulled) or
        OllamaError (this one request failed)."""
        payload = {
            "model": self.model,
            "messages": messages,
            "format": schema,
            "stream": False,
            "options": {"temperature": self.temperature, "num_predict": MAX_REPLY_TOKENS,
                        **({"num_ctx": ctx} if self.fit_context and (ctx := context_for(messages)) else {})},
        }
        try:
            response = await self.client.post(self.url, json=payload, timeout=self.timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise OllamaUnavailable(
                f"Could not reach Ollama at {self.url}. Is the PC on, with Ollama running?"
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


# --- Which models are installed -------------------------------------------------


async def ollama_answers(client: httpx.AsyncClient, settings: OllamaSettings,
                         timeout: float = 3.0) -> bool:
    """Whether Ollama is up: the PC it runs on may be off, and is outside the
    scoring window. A model list is the cheapest thing to ask for."""
    try:
        response = await client.get(f"{base_url(settings)}/api/tags", timeout=timeout)
    except httpx.HTTPError:
        return False
    return response.status_code < 400


@dataclass(frozen=True)
class InstalledModel:
    name: str
    size_gb: float


async def installed_models(client: httpx.AsyncClient, settings: OllamaSettings) -> list[InstalledModel]:
    """The models Ollama has, for choosing which to try. Embedding models are
    left out: they cannot write a draft. Raises ``OllamaUnavailable``."""
    url = f"{base_url(settings)}/api/tags"
    try:
        response = await client.get(url, timeout=10.0)
    except httpx.HTTPError as exc:
        raise OllamaUnavailable(f"Could not reach Ollama at {url}. Is the PC on, with Ollama running?") from exc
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


async def free_gpu(client: httpx.AsyncClient, settings: OllamaSettings) -> list[str]:
    """Ask Ollama to unload every model it has loaded, and return their names.

    Used around a model trial so each model starts on an empty GPU: Ollama keeps a
    model for minutes after its last use and, when two do not both fit, can load the
    next one partly onto the CPU -- slow, and not a fair test. Never raises: a
    failure only means the GPU is not cleared.
    """
    freed: list[str] = []
    try:
        response = await client.get(f"{base_url(settings)}/api/ps", timeout=10.0)
        loaded = [str(m.get("name") or m.get("model") or "") for m in (response.json().get("models") or [])]
        for name in filter(None, loaded):
            # An empty request with keep_alive 0 is Ollama's documented unload.
            await client.post(
                f"{base_url(settings)}/api/generate",
                json={"model": name, "keep_alive": 0}, timeout=30.0,
            )
            freed.append(name)
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.info("Could not free the GPU: %s", exc)
    return freed
