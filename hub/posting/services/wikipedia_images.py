"""Author photos from Wikipedia.

Wikiquote pages rarely carry a picture, but the same person's Wikipedia page
almost always leads with one hosted on Wikimedia Commons. Commons records a
licence for every file, so this only keeps an image whose licence permits
reuse -- public domain, CC0, CC BY or CC BY-SA -- and stores the credit next
to it. Everything else is refused with the reason, because a photo that looks
fine on a card is still someone's copyright.

CC BY and CC BY-SA ask for attribution. Cards do not print a credit, so the
credit is kept on the photo (shown on the Authors page) for whoever writes the
caption; tightening ``ACCEPTED`` to public domain and CC0 alone removes the
question.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from html import unescape
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.models import Author, AuthorImage
from hub.posting.uploads import UploadRejected, _verify_image

logger = logging.getLogger(__name__)

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"

USER_AGENT = (
    "social-posting-dashboard/0.1 "
    "(https://github.com/DataSpotting/CC-SocialPosting)"
)
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
CHUNK_BYTES = 64 * 1024

#: Commons' mime type -> the extension the file is stored under.
IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}

#: What a Commons ``LicenseShortName`` has to look like to be kept.
ACCEPTED = re.compile(
    r"^(public domain|pd\b|cc0|cc[ -]by(?:[ -]sa)?[ -]\d)", re.IGNORECASE
)
#: NonCommercial and NoDerivatives forbid what a quote card does with a photo
#: (recolour it, post it from a brand account), whatever else the name says.
REFUSED = re.compile(r"(?:^|[ -])(?:nc|nd)(?:[ -]|$)", re.IGNORECASE)

_TAG = re.compile(r"<[^>]+>")
_WHITESPACE = re.compile(r"\s+")


class NoFreeImage(Exception):
    """There is no photo to take, and the message says why."""


class AlreadyHavePhoto(NoFreeImage):
    """The author's pool already holds this exact Commons file."""


@dataclass(frozen=True)
class WikipediaPhoto:
    path: Path
    source_name: str
    license: str
    credit: str | None


def build_client() -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport."""
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True
    )


def is_free_licence(name: str | None) -> bool:
    if not name:
        return False
    name = name.strip()
    return bool(ACCEPTED.match(name)) and not REFUSED.search(name)


def _plain(html: str | None) -> str | None:
    """Commons metadata values are HTML fragments; the credit wants prose."""
    if not html:
        return None
    text = _WHITESPACE.sub(" ", unescape(_TAG.sub("", html))).strip()
    return text or None


async def _get_json(client: httpx.AsyncClient, url: str, params: dict) -> dict:
    try:
        response = await client.get(url, params=params)
    except httpx.RequestError as exc:
        raise NoFreeImage(f"Could not reach Wikipedia: {exc}") from exc
    if response.status_code != 200:
        raise NoFreeImage(f"Wikipedia answered HTTP {response.status_code}.")
    try:
        return response.json()
    except ValueError as exc:
        raise NoFreeImage("Wikipedia sent something that is not JSON.") from exc


async def find_lead_image(client: httpx.AsyncClient, title: str) -> tuple[str, str]:
    """(file name on Commons, url of the original) for a page's lead image."""
    payload = await _get_json(
        client,
        WIKIPEDIA_API,
        {
            "action": "query",
            "titles": title,
            "prop": "pageimages",
            "piprop": "original|name",
            "redirects": "1",
            "format": "json",
            "formatversion": "2",
        },
    )
    pages = payload.get("query", {}).get("pages") or []
    page = pages[0] if pages else {}
    if page.get("missing") or not page:
        raise NoFreeImage(f"Wikipedia has no page called {title!r}.")

    name = page.get("pageimage")
    source = (page.get("original") or {}).get("source")
    if not name or not source:
        raise NoFreeImage(f"The Wikipedia page for {title} has no lead image.")
    return name, source


async def fetch_licence(client: httpx.AsyncClient, file_name: str) -> dict:
    """The licence, credit and mime type Commons holds for one file."""
    payload = await _get_json(
        client,
        COMMONS_API,
        {
            "action": "query",
            "titles": f"File:{file_name}",
            "prop": "imageinfo",
            "iiprop": "extmetadata|mime|url",
            "format": "json",
            "formatversion": "2",
        },
    )
    pages = payload.get("query", {}).get("pages") or []
    info = ((pages[0] if pages else {}).get("imageinfo") or [{}])[0]
    if not info:
        raise NoFreeImage(f"Commons has no record of {file_name}.")

    meta = info.get("extmetadata") or {}

    def value(key: str) -> str | None:
        return _plain((meta.get(key) or {}).get("value"))

    return {
        "license": value("LicenseShortName"),
        "credit": value("Artist") or value("Credit"),
        "mime": info.get("mime"),
    }


async def _download(
    client: httpx.AsyncClient, url: str, target: Path, max_bytes: int
) -> None:
    written = 0
    try:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise NoFreeImage(f"The image itself answered HTTP {response.status_code}.")
            with target.open("wb") as handle:
                async for chunk in response.aiter_bytes(CHUNK_BYTES):
                    written += len(chunk)
                    if written > max_bytes:
                        raise NoFreeImage("The image is larger than the upload limit.")
                    handle.write(chunk)
    except httpx.RequestError as exc:
        raise NoFreeImage(f"Could not download the image: {exc}") from exc
    if written == 0:
        raise NoFreeImage("The image download was empty.")


async def fetch_lead_image(
    client: httpx.AsyncClient, title: str, *, directory: Path, max_bytes: int
) -> WikipediaPhoto:
    """Download an author's Wikipedia photo into ``directory``.

    Raises :class:`NoFreeImage` when there is nothing usable. Nothing is left
    on disk in that case.
    """
    file_name, source_url = await find_lead_image(client, title)
    details = await fetch_licence(client, file_name)

    licence = details["license"]
    if not is_free_licence(licence):
        shown = licence or "no licence listed"
        raise NoFreeImage(
            f"The photo of {title} ({file_name}) is not freely licensed: {shown}."
        )

    suffix = IMAGE_TYPES.get(details["mime"] or "")
    if suffix is None:
        raise NoFreeImage(f"{file_name} is {details['mime']!r}, not JPEG, PNG or WebP.")

    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{uuid.uuid4().hex}{suffix}"
    try:
        await _download(client, source_url, target, max_bytes)
        await asyncio.to_thread(_verify_image, target, file_name)
    except UploadRejected as exc:
        target.unlink(missing_ok=True)
        raise NoFreeImage(str(exc)) from exc
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    return WikipediaPhoto(
        path=target, source_name=file_name, license=licence, credit=details["credit"]
    )


async def import_author_photo(
    session: AsyncSession,
    client: httpx.AsyncClient,
    author: Author,
    *,
    max_bytes: int,
) -> AuthorImage:
    """Fetch an author's Wikipedia photo and add it to their pool.

    The one place this is done, shared by the Authors page button and the bulk
    script. Raises :class:`NoFreeImage` when there is nothing usable, and its
    subclass :class:`AlreadyHavePhoto` when the pool already holds that file.
    """
    author_id = author.id
    held = {image.file_name for image in author.images}

    photo = await fetch_lead_image(
        client,
        author.name,
        directory=settings.author_images_dir / str(author_id),
        max_bytes=max_bytes,
    )

    # A second download of the same file would get a fresh name on disk and
    # slip past uq_author_image_path, so compare the Commons file name instead.
    if photo.source_name in held:
        photo.path.unlink(missing_ok=True)
        raise AlreadyHavePhoto(f"{author.name} already has {photo.source_name}.")

    image = AuthorImage(
        author_id=author_id,
        image_path=str(photo.path),
        file_name=photo.source_name[:255],
        credit=photo.credit[:500] if photo.credit else None,
        license=photo.license[:100],
    )
    session.add(image)
    await session.commit()
    return image
