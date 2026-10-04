"""Meme templates from Imgflip and Memegen, browsed rather than stored.

Both publish their template lists for free with no key: Imgflip's most-used
hundred (``/get_memes``) and Memegen's couple of hundred (``/templates``). The
merged list is kept in memory for ``CATALOG_TTL`` -- nothing goes to disk -- and
a chosen template's picture is fetched by the droplet and handed to the browser
as it is. The browser has to get it from here, not from the other site: a
canvas that has drawn another site's picture can no longer be saved, unless that
site says it may, and the meme maker has to save what it draws.

Only a picture link that came from one of the two lists is ever fetched, and
only from their own hosts over HTTPS, redirects included (each hop is checked
before it is followed): otherwise this would be a way to make the droplet fetch
any address it was given. Answers are size-capped and must decode as a picture.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

logger = logging.getLogger(__name__)

IMGFLIP_LIST = "https://api.imgflip.com/get_memes"
MEMEGEN_LIST = "https://api.memegen.link/templates"
#: Where a template's picture may come from. Nothing else is ever fetched.
IMAGE_HOSTS = frozenset({"i.imgflip.com", "api.memegen.link"})
SOURCES = ("imgflip", "memegen")

CATALOG_TTL = 12 * 3600
#: How long a failed list is left alone before it is asked again.
RETRY_AFTER = 300
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_REDIRECTS = 3
USER_AGENT = "social-posting-dashboard/0.1 (https://github.com/DataSpotting/CC-SocialPosting)"
TIMEOUT = httpx.Timeout(15.0, connect=8.0)

_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}


class TemplateUnavailable(Exception):
    """The picture could not be had; the message says why."""


@dataclass
class Template:
    source: str
    id: str
    name: str
    boxes: int
    url: str
    keywords: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    def public(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "id": self.id,
            "name": self.name,
            "boxes": self.boxes,
            # Shown straight from the site: an <img> may show another site's
            # picture; only drawing it on the canvas needs it to come from here.
            "thumb": self.url,
            "image": f"/api/memes/catalog/{self.source}/{self.id}/image",
        }


@dataclass
class _Cache:
    templates: dict[str, Template] = field(default_factory=dict)
    fetched_at: float = 0.0
    errors: dict[str, str] = field(default_factory=dict)


_cache = _Cache()


def build_client() -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport.

    Redirects are not followed automatically: each hop is checked first.
    """
    return httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=False)


def allowed_image_url(url: str) -> bool:
    parts = urlsplit(url or "")
    return parts.scheme == "https" and (parts.hostname or "").lower() in IMAGE_HOSTS


def _clean_boxes(raw: Any, default: int) -> int:
    try:
        return max(1, min(int(raw), 8))
    except (TypeError, ValueError):
        return default


def parse_imgflip(payload: Any) -> list[Template]:
    """Imgflip's ``{"data": {"memes": [...]}}``; anything unexpected is skipped."""
    memes = ((payload or {}).get("data") or {}).get("memes") if isinstance(payload, dict) else None
    out = []
    for item in memes or []:
        if not isinstance(item, dict):
            continue
        tid, url, name = str(item.get("id") or ""), str(item.get("url") or ""), str(item.get("name") or "").strip()
        if _ID.match(tid) and name and allowed_image_url(url):
            out.append(Template("imgflip", tid, name[:120], _clean_boxes(item.get("box_count"), 2), url))
    return out


def parse_memegen(payload: Any) -> list[Template]:
    """Memegen's list of templates, each with a ``blank`` picture."""
    out = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        tid, url, name = str(item.get("id") or ""), str(item.get("blank") or ""), str(item.get("name") or "").strip()
        keywords = [str(k) for k in item.get("keywords") or [] if isinstance(k, str)][:20]
        if _ID.match(tid) and name and allowed_image_url(url):
            out.append(Template("memegen", tid, name[:120], _clean_boxes(item.get("lines"), 2), url, keywords))
    return out


async def _fetch_list(client: httpx.AsyncClient, url: str) -> Any:
    response = await client.get(url, headers={"Accept": "application/json"})
    response.raise_for_status()
    return response.json()


async def catalog(*, refresh: bool = False, now: float | None = None) -> _Cache:
    """The merged template list, from memory while it is fresh.

    One site being down leaves the other's templates, and its error, rather
    than failing the whole list.
    """
    now = time.time() if now is None else now
    age = now - _cache.fetched_at
    stale = age > CATALOG_TTL or (_cache.errors and age > RETRY_AFTER) or not _cache.templates
    if not refresh and not stale:
        return _cache
    templates: dict[str, Template] = {}
    errors: dict[str, str] = {}
    async with build_client() as client:
        results = await asyncio.gather(
            _fetch_list(client, IMGFLIP_LIST), _fetch_list(client, MEMEGEN_LIST), return_exceptions=True
        )
    for source, result, parse in zip(SOURCES, results, (parse_imgflip, parse_memegen), strict=True):
        if isinstance(result, Exception):
            logger.warning("Meme templates from %s unavailable: %s", source, result)
            errors[source] = f"{source} could not be reached"
            # Keep what we had from it rather than losing it to one bad fetch.
            templates.update({k: t for k, t in _cache.templates.items() if t.source == source})
            continue
        for template in parse(result):
            templates[template.key] = template
    _cache.templates, _cache.errors, _cache.fetched_at = templates, errors, now
    return _cache


def search(templates: list[Template], query: str) -> list[Template]:
    """Every word must appear in the name or the keywords; most popular first
    (each site lists its own in that order, and Imgflip's go first)."""
    words = [w for w in (query or "").casefold().split() if w]
    if not words:
        return templates
    out = []
    for template in templates:
        haystack = " ".join([template.name, *template.keywords]).casefold()
        if all(word in haystack for word in words):
            out.append(template)
    return out


async def lookup(source: str, template_id: str) -> Template | None:
    if source not in SOURCES or not _ID.match(template_id or ""):
        return None
    key = f"{source}:{template_id}"
    found = (await catalog()).templates.get(key)
    if found is None and _cache.fetched_at and time.time() - _cache.fetched_at > RETRY_AFTER:
        found = (await catalog(refresh=True)).templates.get(key)
    return found


def _check_picture(data: bytes) -> str:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as image:
            kind = image.format
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise TemplateUnavailable("The template's picture is not a readable image.") from exc
    if kind not in _TYPES:
        raise TemplateUnavailable("The template's picture is in a format the app does not take.")
    return _TYPES[kind]


async def fetch_picture(template: Template) -> tuple[bytes, str]:
    """The template's picture and its media type."""
    url = template.url
    async with build_client() as client:
        for _ in range(MAX_REDIRECTS + 1):
            if not allowed_image_url(url):
                raise TemplateUnavailable("The template's picture is somewhere this app does not fetch from.")
            async with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                if response.status_code != 200:
                    raise TemplateUnavailable(f"The template's picture could not be fetched ({response.status_code}).")
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_IMAGE_BYTES:
                        raise TemplateUnavailable("The template's picture is too large.")
                    chunks.append(chunk)
                data = b"".join(chunks)
                break
        else:
            raise TemplateUnavailable("The template's picture redirected too many times.")
    media_type = await asyncio.to_thread(_check_picture, data)
    return data, media_type
