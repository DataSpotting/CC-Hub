"""Talking to the posting app on the droplet (DataSpotting/CC-SocialPosting).

The droplet holds the platform credentials and does the posting; this client
hands it approved stories and asks afterwards how they went. Everything but
the wake-up ping carries the bearer token the posting app checks.

Errors come in two kinds, because the caller does different things with them:
``DropletUnavailable`` means try again later (the post waits as ``approved``),
``DropletRejected`` means the droplet looked at the post and said no (it goes
back to a draft, with each platform's reason).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from hub.curator import links
from hub.curator.config import CuratorSettings

logger = logging.getLogger(__name__)


class DropletError(Exception):
    pass


class DropletUnavailable(DropletError):
    """Not reachable, not configured, or answered in a way that says retry."""


class DropletRejected(DropletError):
    """The droplet refused this post. ``platforms`` says why, per platform."""

    def __init__(
        self,
        message: str,
        platforms: dict[str, Any] | None = None,
        unknown_images: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.platforms = platforms or {}
        #: Photo ids the droplet no longer has; uploading again fixes those.
        self.unknown_images = list(unknown_images or [])

    def reasons(self) -> list[str]:
        out = []
        for name, verdict in self.platforms.items():
            if isinstance(verdict, dict) and not verdict.get("ok", True):
                out.append(f"{name}: {verdict.get('error') or 'refused'}")
        return out or [str(self)]


def droplet_origin(settings: CuratorSettings) -> str:
    """scheme://host of the posting app as the browser sees it, which a popup's
    reply must come from: the public address, not the one this app calls."""
    parts = urlsplit(settings.droplet_public)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def compose_url(
    settings: CuratorSettings,
    tool: str,
    *,
    words: str,
    text: str = "",
    link: str = "",
    credit: str = "",
    send_back: bool = False,
) -> str:
    """A link into the posting app's Compose page with a story already in it.

    Memes and quote cards are made in that page (in the browser, on top of its
    photo library and card designs), and it cannot be reached from the droplet
    back to this PC, so the hand-over is the address itself. ``tool`` is
    "meme" or "card". Empty when no droplet is configured. A Google News link
    is left off: it is not one to post. ``send_back`` asks the page, opened as a
    popup, to hand the finished picture back to this page (``return=1``); the
    droplet only does so for the origin its own settings name. The browser
    opens it, so it is the public address (``DROPLET_PUBLIC_URL``).
    """
    if not settings.droplet_public:
        return ""
    if links.is_google_news(link):
        link = ""
    params = {"open": tool, **({"return": "1"} if send_back else {}), "words": words[:300], "text": text[:2000], "link": link[:1500],
              "credit": credit[:120]}
    return f"{settings.droplet_public}/compose?{urlencode({k: v for k, v in params.items() if v})}"


#: Answers to a hand-off that say the post itself is wrong, so it goes back to
#: a draft with the reason rather than waiting to be sent again unchanged:
#: malformed, conflicting, too large, a type it cannot take. A 404 is left
#: out (an older droplet without the route), as is 429 (only time fixes it).
REFUSED = {400, 409, 413, 415, 422}


@dataclass
class Submitted:
    droplet_post_id: int
    platforms: dict[str, Any] = field(default_factory=dict)


class DropletClient:
    def __init__(
        self,
        settings: CuratorSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.transport = transport
        #: Swappable so tests do not wait ten real seconds.
        self.sleep = sleep

    # --- plumbing ---

    def _client(self) -> httpx.AsyncClient:
        if not self.settings.posting_configured:
            raise DropletUnavailable(
                "Posting is not set up: DROPLET_URL and CURATOR_API_TOKEN are empty "
                "in the hub's .env."
            )
        return httpx.AsyncClient(
            base_url=self.settings.droplet_url,
            timeout=self.settings.droplet_timeout_seconds,
            transport=self.transport,
            headers={"Authorization": f"Bearer {self.settings.curator_api_token}"},
        )

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async with self._client() as client:
            try:
                response = await client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                # Name the address: "getaddrinfo failed" alone does not say whether
                # DROPLET_URL is stale, mistyped or only unreachable from this PC.
                raise DropletUnavailable(
                    f"Could not reach the droplet at {self.settings.droplet_url}: "
                    f"{exc.__class__.__name__}: {exc}"
                ) from exc
        if response.status_code == 401:
            # Not a transient fault, but nothing a redraft fixes either: the
            # post waits until the operator fixes the token.
            raise DropletUnavailable(
                "The droplet refused the token: CURATOR_API_TOKEN differs between "
                "the curator's and the posting app's settings."
            )
        if response.status_code == 503:
            raise DropletUnavailable(_detail(response, "The droplet's curator API is off."))
        if response.status_code >= 500:
            raise DropletUnavailable(f"The droplet answered HTTP {response.status_code}.")
        return response

    # --- calls ---

    async def wake(self) -> None:
        """Ping ``/health``. Raises DropletUnavailable if the droplet is not up."""
        response = await self._request("GET", "/health")
        if response.status_code != 200:
            raise DropletUnavailable(f"The droplet's health check said {response.status_code}.")

    async def wake_and_wait(self) -> None:
        """The buffer before posting: ping, then give it ``DROPLET_WAKE_SECONDS``."""
        await self.wake()
        if self.settings.droplet_wake_seconds > 0:
            await self.sleep(self.settings.droplet_wake_seconds)

    async def platforms(self) -> dict[str, Any]:
        response = await self._request("GET", "/api/curator/platforms")
        if response.status_code != 200:
            raise DropletUnavailable(f"Platform list: HTTP {response.status_code}.")
        try:
            return response.json()
        except ValueError as exc:
            # A page that is not JSON (a proxy's error page, say) is a droplet
            # that cannot answer: callers keep the cached rules, rather than the
            # Draft and Posts pages failing with a 500.
            raise DropletUnavailable("Platform list: the droplet's answer was not JSON.") from exc

    async def validate(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Each platform's verdict on this post. Writes nothing on the droplet."""
        response = await self._request(
            "POST", "/api/curator/posts", json={**payload, "validate_only": True}
        )
        if response.status_code == 422:
            raise _rejected(_json(response))
        if response.status_code != 200:
            raise DropletUnavailable(f"Validation: HTTP {response.status_code}.")
        return _json(response)

    async def submit(self, payload: dict[str, Any]) -> Submitted:
        response = await self._request("POST", "/api/curator/posts", json=payload)
        body = _json(response)
        if response.status_code == 422:
            raise _rejected(body)
        if response.status_code in REFUSED:
            raise DropletRejected(
                str(body.get("error") or body.get("detail") or f"The droplet refused it: HTTP {response.status_code}.")
            )
        if response.status_code not in (200, 201) or "id" not in body:
            raise DropletUnavailable(f"Submit: HTTP {response.status_code}.")
        return Submitted(droplet_post_id=int(body["id"]), platforms=body.get("platforms") or {})

    async def upload_media(self, path: Path, content_type: str) -> str:
        """Hand one photo to the droplet ahead of its post. Returns its media id."""
        response = await self._request(
            "POST",
            "/api/curator/media",
            files={"image": (path.name, path.read_bytes(), content_type)},
        )
        body = _json(response)
        if response.status_code in (404, 405):
            # Only an older droplet has no such route; the post waits for it.
            raise DropletUnavailable(
                "The droplet cannot take photos yet: deploy the CC-SocialPosting "
                "update that adds /api/curator/media."
            )
        if response.status_code == 422:
            raise DropletRejected(f"Photo refused: {body.get('error') or 'unreadable'}")
        if response.status_code != 201 or not body.get("media_id"):
            raise DropletUnavailable(f"Photo upload: HTTP {response.status_code}.")
        return str(body["media_id"])

    async def statuses(self, droplet_ids: list[int]) -> list[dict[str, Any]]:
        if not droplet_ids:
            return []
        ids = ",".join(str(i) for i in droplet_ids)
        response = await self._request("GET", "/api/curator/posts", params={"ids": ids})
        if response.status_code != 200:
            raise DropletUnavailable(f"Status: HTTP {response.status_code}.")
        return _json(response).get("posts") or []

    async def reschedule(self, droplet_id: int, scheduled_time: str) -> str | None:
        """Move a pending post. Returns the time the droplet now holds (ISO)."""
        response = await self._request(
            "POST",
            f"/api/curator/posts/{droplet_id}/reschedule",
            json={"scheduled_time": scheduled_time},
        )
        body = _json(response)
        if response.status_code == 200:
            return body.get("scheduled_time")
        raise DropletRejected(body.get("error") or f"Reschedule: HTTP {response.status_code}.")

    async def cancel(self, droplet_id: int) -> str:
        response = await self._request("POST", f"/api/curator/posts/{droplet_id}/cancel")
        body = _json(response)
        if response.status_code == 200:
            return str(body.get("status") or "cancelled")
        raise DropletRejected(body.get("error") or f"Cancel: HTTP {response.status_code}.")


def _rejected(body: dict[str, Any]) -> DropletRejected:
    return DropletRejected(
        body.get("error") or "Refused.", body.get("platforms"), body.get("unknown_images")
    )


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _detail(response: httpx.Response, default: str) -> str:
    detail = _json(response).get("detail")
    return str(detail) if detail else default
