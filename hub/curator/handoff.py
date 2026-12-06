"""Handing approved posts to the posting part, and reading back how they went.

The posting part holds the platform credentials and does the posting
(``hub.posting.services.curator_handoff``). When it was an app on another machine (the
"droplet", a name that survives in ``droplet_post_id``) this was an HTTP client with a token,
a wake-up ping and a photo upload route; in the hub it calls those functions in this process,
each with a posting session of its own.

Errors still come in two kinds, because the caller does different things with them:
``PostingRejected`` means posting looked at the post and said no (it goes back to a draft,
with each platform's reason); ``PostingUnavailable`` means it failed for a reason of its own
-- its database, a bug -- and the post waits as ``approved`` for the next try, with the same
idempotency key, so a hand-off that did arrive cannot post twice.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from hub.curator import links
from hub.curator.config import CuratorSettings

logger = logging.getLogger(__name__)


class PostingError(Exception):
    pass


class PostingUnavailable(PostingError):
    """Posting failed in a way that says try again later."""


class PostingRejected(PostingError):
    """Posting refused this post. ``platforms`` says why, per platform."""

    def __init__(
        self,
        message: str,
        platforms: dict[str, Any] | None = None,
        unknown_images: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.platforms = platforms or {}
        #: Photo ids posting no longer has; storing them again fixes those.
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


@dataclass
class Submitted:
    droplet_post_id: int
    platforms: dict[str, Any] = field(default_factory=dict)


class LocalPosting:
    """The posting part in this process: each call in a posting session of its own.

    Imported when first used, so the curator can be imported (and tested) without it.
    """

    async def _call(self, name: str, *args):
        from hub.posting import database
        from hub.posting.services import curator_handoff

        async with database.SessionLocal() as db:
            return await getattr(curator_handoff, name)(db, *args)

    async def platforms(self) -> dict[str, Any]:
        return await self._call("platforms")

    async def hand_over(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._call("hand_over", payload)

    async def statuses(self, ids: list[int]) -> list[dict[str, Any]]:
        return await self._call("statuses", ids)

    async def reschedule(self, post_id: int, when: datetime) -> dict[str, Any]:
        return await self._call("reschedule", post_id, when)

    async def cancel(self, post_id: int) -> dict[str, Any]:
        return await self._call("cancel", post_id)

    async def store_photo(self, path: Path, content_type: str) -> str:
        from hub.posting.services import curator_handoff

        return await curator_handoff.store_photo(path, content_type)


class PostingClient:
    """What the curator asks of posting. ``posting`` is swappable so tests need no posting
    database; ``sleep`` so they do not wait for the follow-up polls."""

    def __init__(
        self,
        settings: CuratorSettings | None = None,
        *,
        posting: Any = None,
        sleep=asyncio.sleep,
    ) -> None:
        self.settings = settings
        self.posting = posting or LocalPosting()
        self.sleep = sleep

    async def _ask(self, name: str, *args):
        from hub.posting.services.curator_handoff import HandoffRefused

        try:
            return await getattr(self.posting, name)(*args)
        except HandoffRefused as exc:
            raise PostingRejected(str(exc), exc.platforms, exc.unknown_images) from exc
        except Exception as exc:
            logger.exception("Posting failed on %s", name)
            raise PostingUnavailable(f"Posting failed: {exc.__class__.__name__}: {exc}") from exc

    async def platforms(self) -> dict[str, Any]:
        return await self._ask("platforms")

    async def validate(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Each platform's verdict on this post. Stores nothing."""
        return await self._ask("hand_over", {**payload, "validate_only": True})

    async def submit(self, payload: dict[str, Any]) -> Submitted:
        body = await self._ask("hand_over", payload)
        return Submitted(droplet_post_id=int(body["id"]), platforms=body.get("platforms") or {})

    async def upload_media(self, path: Path, content_type: str) -> str:
        """Hand one photo to posting ahead of its post. Returns its media id."""
        return await self._ask("store_photo", path, content_type)

    async def statuses(self, droplet_ids: list[int]) -> list[dict[str, Any]]:
        if not droplet_ids:
            return []
        return await self._ask("statuses", list(droplet_ids))

    async def reschedule(self, droplet_id: int, scheduled_time: str) -> str | None:
        """Move a pending post. Returns the time posting now holds (ISO)."""
        body = await self._ask("reschedule", droplet_id, datetime.fromisoformat(scheduled_time))
        return body.get("scheduled_time")

    async def cancel(self, droplet_id: int) -> str:
        body = await self._ask("cancel", droplet_id)
        return str(body.get("status") or "cancelled")
