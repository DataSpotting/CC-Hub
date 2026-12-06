"""GIF search, from GIPHY, for the GIF picker on Compose.

Like the meme templates this is browsed and not stored: the picker lists
matches, and the one chosen is fetched here, handed to the browser, and joins
the post as an ordinary upload (so it gets the same checks, and the post owns
its copy, deleted once the post has gone out).

It needs a key (``GIPHY_API_KEY``); without one the search says so and nothing
else is affected. A GIF's file is only ever fetched from GIPHY's own media hosts
over HTTPS, redirects included, and only for an id GIPHY itself answered for --
this must not become a way to make the droplet fetch any address it is given.
GIPHY asks that its name be shown wherever its results are; the picker does.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from hub.posting.config import settings

logger = logging.getLogger(__name__)

API = "https://api.giphy.com/v1/gifs"
#: Where a GIF's picture may come from. Nothing else is ever fetched.
MEDIA_HOST = re.compile(r"^(?:media\d*|i)\.giphy\.com$")
PAGE_SIZE = 24
MAX_REDIRECTS = 3
TIMEOUT = httpx.Timeout(15.0, connect=8.0)
USER_AGENT = "social-posting-dashboard/0.1 (https://github.com/DataSpotting/CC-SocialPosting)"
#: Renditions to send, best first. The first within the size cap is used; the
#: original is the sharpest but can be many megabytes.
SEND_RENDITIONS = ("original", "downsized_large", "downsized", "fixed_height")
#: What the picker shows while choosing.
PREVIEW_RENDITIONS = ("fixed_width_small", "fixed_width", "fixed_height_small", "downsized")
RATINGS = ("g", "pg", "pg-13", "r")

_ID = re.compile(r"^[A-Za-z0-9]{4,40}$")


class GifUnavailable(Exception):
    """The search or the file could not be had; the message says why."""


class NotConfigured(GifUnavailable):
    """No GIPHY key is set."""


def build_client() -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport."""
    return httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=False)


def configured() -> bool:
    return bool(settings.giphy_api_key.strip())


def allowed_media_url(url: str) -> bool:
    parts = urlsplit(url or "")
    return parts.scheme == "https" and bool(MEDIA_HOST.match((parts.hostname or "").lower()))


def _rendition(images: Any, names: tuple[str, ...], max_bytes: int | None = None) -> dict | None:
    """The first named rendition with a usable GIF address (and within
    ``max_bytes`` when it says how big it is)."""
    if not isinstance(images, dict):
        return None
    for name in names:
        item = images.get(name)
        if not isinstance(item, dict) or not allowed_media_url(str(item.get("url") or "")):
            continue
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if max_bytes and size > max_bytes:
            continue
        return item
    return None


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


@dataclass
class Gif:
    id: str
    title: str
    preview: str
    width: int
    height: int

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            # Shown straight from GIPHY; the picture that joins the post comes
            # through /api/gifs/<id>/file.
            "preview": self.preview,
            "width": self.width,
            "height": self.height,
            "file": f"/api/gifs/{self.id}/file",
        }


def parse_results(payload: Any) -> tuple[list[Gif], int | None]:
    """GIPHY's ``{"data": [...], "pagination": {...}}``; anything unexpected is
    skipped. Returns the GIFs and the offset of the next page, or None."""
    if not isinstance(payload, dict):
        return [], None
    out: list[Gif] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        gif_id = str(item.get("id") or "")
        preview = _rendition(item.get("images"), PREVIEW_RENDITIONS)
        if not _ID.match(gif_id) or preview is None:
            continue
        out.append(Gif(gif_id, " ".join(str(item.get("title") or "").split())[:120],
                       preview["url"], _int(preview.get("width")), _int(preview.get("height"))))
    page = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
    offset, count, total = _int(page.get("offset")), _int(page.get("count")), _int(page.get("total_count"))
    following = offset + count
    return out, (following if count and following < total else None)


def _params(**extra: Any) -> dict[str, Any]:
    rating = settings.giphy_rating if settings.giphy_rating in RATINGS else "pg-13"
    return {"api_key": settings.giphy_api_key.strip(), "rating": rating, **extra}


async def search(query: str, offset: int = 0) -> tuple[list[Gif], int | None]:
    """GIFs matching ``query`` (trending when it is blank) and the next offset."""
    if not configured():
        raise NotConfigured(
            "GIF search needs a GIPHY key: set GIPHY_API_KEY in .env (free from "
            "developers.giphy.com) and restart. Uploading a GIF still works."
        )
    query = " ".join((query or "").split())[:100]
    path, params = (
        ("/search", _params(q=query, limit=PAGE_SIZE, offset=max(0, offset), lang="en"))
        if query
        else ("/trending", _params(limit=PAGE_SIZE, offset=max(0, offset)))
    )
    async with build_client() as client:
        try:
            response = await client.get(API + path, params=params, headers={"Accept": "application/json"})
        except httpx.RequestError as exc:
            logger.warning("GIPHY search failed: %s", exc)
            raise GifUnavailable("GIPHY could not be reached.") from exc
    if response.status_code in (401, 403):
        raise GifUnavailable("GIPHY refused the key. Check GIPHY_API_KEY.")
    if response.status_code == 429:
        raise GifUnavailable("GIPHY says that is too many searches for now. Try again in a while.")
    if response.status_code != 200:
        raise GifUnavailable(f"GIPHY answered {response.status_code}.")
    try:
        return parse_results(response.json())
    except ValueError as exc:
        raise GifUnavailable("GIPHY sent something that was not a list of GIFs.") from exc


async def fetch_gif(gif_id: str) -> bytes:
    """The GIF's file: asked of GIPHY by id, then fetched from its media host.

    Sized to fit what the upload limit allows; a GIF with no rendition small
    enough is refused with a message that says so.
    """
    if not configured():
        raise NotConfigured("GIF search needs GIPHY_API_KEY.")
    if not _ID.match(gif_id or ""):
        raise GifUnavailable("That is not a GIPHY id.")
    limit = settings.max_upload_mb * 1024 * 1024
    async with build_client() as client:
        try:
            info = await client.get(f"{API}/{gif_id}", params=_params(), headers={"Accept": "application/json"})
        except httpx.RequestError as exc:
            raise GifUnavailable("GIPHY could not be reached.") from exc
        if info.status_code == 404:
            raise GifUnavailable("GIPHY no longer has that GIF.")
        if info.status_code != 200:
            raise GifUnavailable(f"GIPHY answered {info.status_code}.")
        try:
            data = info.json().get("data") or {}
        except (ValueError, AttributeError) as exc:
            raise GifUnavailable("GIPHY sent something that was not a GIF.") from exc
        chosen = _rendition(data.get("images") if isinstance(data, dict) else None, SEND_RENDITIONS, limit)
        if chosen is None:
            raise GifUnavailable("GIPHY has no copy of that GIF small enough to post.")
        url = str(chosen["url"])
        for _ in range(MAX_REDIRECTS + 1):
            if not allowed_media_url(url):
                raise GifUnavailable("The GIF is somewhere this app does not fetch from.")
            try:
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers.get("location", ""))
                        continue
                    if response.status_code != 200:
                        raise GifUnavailable(f"The GIF could not be fetched ({response.status_code}).")
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > limit:
                            raise GifUnavailable("The GIF is larger than the upload limit.")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    break
            except httpx.RequestError as exc:
                raise GifUnavailable("The GIF could not be fetched.") from exc
        else:
            raise GifUnavailable("The GIF redirected too many times.")
    _check_gif(body)
    return body


def _check_gif(data: bytes) -> None:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as image:
            kind = image.format
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise GifUnavailable("What came back was not a readable GIF.") from exc
    if kind != "GIF":
        raise GifUnavailable("What came back was not a GIF.")
