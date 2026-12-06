"""Photos attached to a post: stored here, uploaded to the droplet when sent.

Each photo is a file in the data folder's ``media`` (``CURATOR_DATA_DIR``) and an entry in ``PublishedPost.images``:
``{"file": "<name>", "media_id": null | "<droplet id>"}``. The droplet id is
kept once a photo is uploaded, so a retried send names the same file there
instead of uploading it again -- the same reason the idempotency key is.

There is no Pillow here (see CLAUDE.md), so a file is accepted by its first
bytes rather than decoded; the droplet decodes it on arrival and refuses
anything it cannot read.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

from hub.curator.config import get_settings
from hub.curator.models import PublishedPost

#: Bluesky and Mastodon both stop at four; more would be trimmed for them.
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 10 * 1024 * 1024

CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


class ImageRejected(ValueError):
    """Shown to the operator as is."""


def media_dir() -> Path:
    return get_settings().curator_data_dir / "media"


def sniff(head: bytes) -> str | None:
    """The file extension these leading bytes belong to, or None."""
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def images_of(post: PublishedPost) -> list[dict]:
    return [dict(entry) for entry in (post.images or []) if isinstance(entry, dict)]


def path_of(name: str) -> Path | None:
    """The stored file for ``name``, if ``name`` is a bare file name that exists.

    A name with any path in it is never resolved, so a URL cannot reach
    outside the media folder.
    """
    if not name or name != Path(name).name or name.startswith("."):
        return None
    path = media_dir() / name
    return path if path.is_file() else None


async def add_images(post: PublishedPost, uploads: list) -> int:
    """Store each upload and list it on the post. Returns how many were added.

    All or nothing: if one is refused, the ones stored before it are removed.
    """
    entries = images_of(post)
    wanted = [u for u in uploads if getattr(u, "filename", None)]
    if not wanted:
        return 0
    if len(entries) + len(wanted) > MAX_IMAGES:
        raise ImageRejected(
            f"A post takes at most {MAX_IMAGES} photos; this one would have "
            f"{len(entries) + len(wanted)}."
        )

    folder = media_dir()
    folder.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    try:
        for upload in wanted:
            # One byte over the limit is enough to know it is too big.
            data = await upload.read(MAX_IMAGE_BYTES + 1)
            if not data:
                raise ImageRejected(f"{upload.filename} is empty.")
            if len(data) > MAX_IMAGE_BYTES:
                raise ImageRejected(
                    f"{upload.filename} is over the "
                    f"{MAX_IMAGE_BYTES // (1024 * 1024)} MB limit."
                )
            suffix = sniff(data[:16])
            if suffix is None:
                raise ImageRejected(
                    f"{upload.filename} is not a JPEG, PNG, GIF or WebP image."
                )
            # Our own name: never trust the one the browser sent.
            target = folder / f"{uuid.uuid4().hex}{suffix}"
            target.write_bytes(data)
            written.append(target)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise

    entries += [{"file": path.name, "media_id": None} for path in written]
    # A new list, so SQLAlchemy sees the JSON column change.
    post.images = entries
    return len(written)


def remove_image(post: PublishedPost, name: str) -> bool:
    entries = images_of(post)
    kept = [entry for entry in entries if entry.get("file") != name]
    if len(kept) == len(entries):
        return False
    post.images = kept or None
    path = path_of(name)
    if path is not None:
        path.unlink(missing_ok=True)
    return True


def forget_uploads(post: PublishedPost, media_ids: list[str] | None = None) -> None:
    """Drop droplet ids so the next send uploads those photos again.

    ``None`` drops them all. Used when the droplet no longer has a file.
    """
    entries = images_of(post)
    for entry in entries:
        if media_ids is None or entry.get("media_id") in media_ids:
            entry["media_id"] = None
    post.images = entries or None


def media_ids(post: PublishedPost) -> list[str]:
    return [str(e["media_id"]) for e in images_of(post) if e.get("media_id")]


def remove_unreferenced(referenced: set[str], *, older_than: datetime) -> int:
    """Delete stored photos no post names, last written before ``older_than``.

    The grace period is for a photo just written by a request that has not
    committed the post yet. Returns how many files went.
    """
    folder = media_dir()
    if not folder.is_dir():
        return 0
    limit = older_than.replace(tzinfo=UTC).timestamp()
    removed = 0
    for path in folder.iterdir():
        if not path.is_file() or path.suffix not in CONTENT_TYPES or path.name in referenced:
            continue
        if path.stat().st_mtime >= limit:
            continue
        path.unlink(missing_ok=True)
        removed += 1
    return removed
