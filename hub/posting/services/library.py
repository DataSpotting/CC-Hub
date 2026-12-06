"""The photo library: photos kept on purpose, to be picked again.

Nothing goes in unless the operator asks -- the Library page, the "Keep in the
library" tick on Compose and the edit page, or "Save to library" in the meme
maker -- so the library only grows by choice. Each photo is stored once, as a
normalised JPEG (the same one ``make_public_jpeg`` makes for a send: EXIF
rotation applied, transparency on white, long side capped), so a 12 MB phone
photo costs a few hundred KB, and the same photo kept twice is one row
(``sha256`` of the stored JPEG is unique).

A post never refers to a library file. Picking one in the browser fetches it
and adds it to the post's file input like any other photo, so the server gets an
ordinary upload, and posting deletes that copy, never the library's.

Files are named here, from a uuid; a name in a request is only ever looked up
in the table, so nothing typed can reach a path.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.models import AppSetting, LibraryPhoto
from hub.posting.services import image_service, settings_service
from hub.posting.timeutils import utcnow

logger = logging.getLogger(__name__)

#: Enough for years of reuse; a cap so a slip cannot fill the droplet's disk.
MAX_PHOTOS = 500
MAX_NAME = 120
PAGE_SIZE = 48

#: The app_settings key the meme maker kept its templates under, before this.
OLD_MEME_KEY = "meme_templates"
_OLD_MEME_FILE = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp|gif)$")


class LibraryError(ValueError):
    """The photo cannot be kept. The message is shown to the operator."""


@dataclass(frozen=True)
class Kept:
    photo: LibraryPhoto
    #: False when the photo was already in the library.
    added: bool


def path_for(photo: LibraryPhoto) -> Path:
    return settings.library_dir / photo.file_name


def url_for(photo: LibraryPhoto) -> str:
    return f"/media/library/{photo.file_name}"


def public(photo: LibraryPhoto) -> dict:
    return {
        "id": photo.id,
        "name": photo.name,
        "url": url_for(photo),
        "width": photo.width,
        "height": photo.height,
        "size": photo.size_bytes,
    }


def clean_name(raw: str | None, fallback: str = "Photo") -> str:
    # One line, no control characters: it is shown as a label everywhere.
    text = " ".join(str(raw or "").split())
    return text[:MAX_NAME] or fallback


def name_from_filename(filename: str | None, fallback: str = "Photo") -> str:
    """"IMG_1234.jpg" -> "IMG_1234"; a pasted photo's made-up name is no better
    than the fallback."""
    stem = Path(filename or "").stem
    if not stem or stem.startswith("pasted-"):
        return clean_name(fallback)
    return clean_name(stem.replace("_", " "), fallback)


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _normalise(source: Path, target: Path) -> tuple[str, int, int, int]:
    """Write the library's JPEG and return its hash, size in pixels and bytes."""
    image_service.make_public_jpeg(source, target)
    data = target.read_bytes()
    with Image.open(target) as stored:
        width, height = stored.size
    return hashlib.sha256(data).hexdigest(), width, height, len(data)


async def count(db: AsyncSession) -> tuple[int, int]:
    """How many photos, and how many bytes they take."""
    row = (
        await db.execute(
            select(func.count(LibraryPhoto.id), func.coalesce(func.sum(LibraryPhoto.size_bytes), 0))
        )
    ).one()
    return int(row[0]), int(row[1])


async def keep(db: AsyncSession, source: Path, name: str) -> Kept:
    """Add a photo, or find it already there. Commits.

    Raises :class:`LibraryError` for an unreadable photo or a full library.
    """
    # A photo picked from the library comes back byte for byte, and making it
    # again would re-encode it into different bytes: match the file as it is
    # first, so picking a photo and ticking "keep" does not keep it twice.
    try:
        as_sent = await asyncio.to_thread(_file_hash, source)
    except OSError as exc:
        raise LibraryError(f"{name}: could not be read.") from exc
    existing = await _by_hash(db, as_sent)
    if existing is not None:
        return Kept(existing, False)

    settings.library_dir.mkdir(parents=True, exist_ok=True)
    target = settings.library_dir / f"{uuid.uuid4().hex}.jpg"
    try:
        digest, width, height, size = await asyncio.to_thread(_normalise, source, target)
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        target.unlink(missing_ok=True)
        raise LibraryError(f"{name}: not a readable image.") from exc

    existing = await _by_hash(db, digest)
    if existing is not None:
        target.unlink(missing_ok=True)
        return Kept(existing, False)
    if (await count(db))[0] >= MAX_PHOTOS:
        target.unlink(missing_ok=True)
        raise LibraryError(
            f"The library is full ({MAX_PHOTOS} photos). Delete some on the Library page first."
        )

    photo = LibraryPhoto(
        file_name=target.name,
        name=clean_name(name),
        sha256=digest,
        width=width,
        height=height,
        size_bytes=size,
        # From the app's clock, like last_used, which it is compared with.
        created_at=utcnow(),
    )
    db.add(photo)
    try:
        await db.commit()
    except IntegrityError:
        # The same photo kept twice at once: the other request won.
        await db.rollback()
        target.unlink(missing_ok=True)
        existing = await _by_hash(db, digest)
        if existing is None:
            raise
        return Kept(existing, False)
    except BaseException:
        await db.rollback()
        target.unlink(missing_ok=True)
        raise
    return Kept(photo, True)


async def keep_quietly(db: AsyncSession, items: list[tuple[Path, str]]) -> tuple[int, list[str]]:
    """Keep each photo of a post that was asked to be kept.

    Never fails the post it came with: the post is already saved, and a photo
    the library could not take is reported, not raised. Returns how many were
    added and the problems.
    """
    added, problems = 0, []
    for source, name in items:
        try:
            kept = await keep(db, source, name)
        except LibraryError as exc:
            problems.append(str(exc))
            continue
        except Exception:
            logger.exception("Could not keep %s in the library", source)
            problems.append(f"{name}: could not be kept in the library.")
            continue
        added += kept.added
    return added, problems


async def _by_hash(db: AsyncSession, digest: str) -> LibraryPhoto | None:
    return (
        await db.execute(select(LibraryPhoto).where(LibraryPhoto.sha256 == digest))
    ).scalar_one_or_none()


def _escape_like(word: str) -> str:
    return word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def search(
    db: AsyncSession, query: str = "", *, offset: int = 0, limit: int = PAGE_SIZE
) -> tuple[list[LibraryPhoto], int]:
    """Photos whose name has every word of ``query``, most recently added or
    used first, and how many match in all."""
    conditions = [
        LibraryPhoto.name.ilike(f"%{_escape_like(word)}%", escape="\\")
        for word in (query or "").split()[:10]
    ]
    total = (
        await db.execute(select(func.count(LibraryPhoto.id)).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(LibraryPhoto)
            .where(*conditions)
            # last_used is never earlier than created_at, so this is "most
            # recently added or used".
            .order_by(func.coalesce(LibraryPhoto.last_used, LibraryPhoto.created_at).desc(), LibraryPhoto.id.desc())
            .offset(max(0, offset))
            .limit(max(1, min(limit, 200)))
        )
    ).scalars().all()
    return list(rows), int(total)


async def rename(db: AsyncSession, photo_id: int, name: str) -> LibraryPhoto | None:
    photo = await db.get(LibraryPhoto, photo_id)
    if photo is None:
        return None
    photo.name = clean_name(name, photo.name)
    await db.commit()
    return photo


async def mark_used(db: AsyncSession, photo_id: int) -> bool:
    photo = await db.get(LibraryPhoto, photo_id)
    if photo is None:
        return False
    photo.last_used = utcnow()
    await db.commit()
    return True


async def remove(db: AsyncSession, photo_id: int) -> bool:
    """Delete a photo for good. Posts that used it keep their own copies."""
    photo = await db.get(LibraryPhoto, photo_id)
    if photo is None:
        return False
    path = path_for(photo)
    await db.execute(delete(LibraryPhoto).where(LibraryPhoto.id == photo_id))
    await db.commit()
    # After the commit: a row without a file would show as a broken picture,
    # a file without a row is only wasted space.
    path.unlink(missing_ok=True)
    return True


async def absorb_meme_templates(db: AsyncSession) -> int:
    """Move the meme templates kept before the library into it, once.

    They were files in media/memes listed in app_settings. Each becomes a
    library photo under its old name; then the setting and the old files go.
    Safe to run on every start: with nothing left to move it does nothing.
    """
    stored = await settings_service._read(db, OLD_MEME_KEY)
    old_dir = settings.meme_templates_dir
    if stored is None:
        return 0
    moved = 0
    sources = []
    for item in stored.get("templates") or []:
        if not isinstance(item, dict) or not _OLD_MEME_FILE.match(str(item.get("file", ""))):
            continue
        source = old_dir / item["file"]
        if not source.is_file():
            continue
        sources.append(source)
        try:
            kept = await keep(db, source, str(item.get("name") or "Meme template"))
        except LibraryError as exc:
            # Left where it is, and the setting with it, for the next start.
            logger.warning("A meme template could not be moved into the library: %s", exc)
            return moved
        moved += kept.added
    await db.execute(delete(AppSetting).where(AppSetting.key == OLD_MEME_KEY))
    await db.commit()
    for source in sources:
        source.unlink(missing_ok=True)
    try:
        old_dir.rmdir()
    except OSError:
        pass  # not there, or something else is in it: leave it be
    if moved:
        logger.info("Moved %d meme template(s) into the photo library.", moved)
    return moved
