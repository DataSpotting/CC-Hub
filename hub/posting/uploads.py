"""Storing uploaded files without first buffering them in memory.

Both upload routes used to do ``data = await upload.read()`` and check the
length afterwards, which materialises the whole body before deciding to reject
it: a 63 MB file that MAX_UPLOAD_MB forbids still cost 63 MB of heap. In
production Nginx caps the body at 32M, but nothing caps it in development, and
the droplet has 1 GB for the app, MySQL and the renderer together.

Starlette spools each part to a temporary file as it arrives and records the
byte count on the way, so ``upload.size`` is known before any of it is read
back. The check is O(1) and the copy is bounded.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path

from fastapi import UploadFile
from PIL import Image

logger = logging.getLogger(__name__)

#: Copy size. Large enough that the syscall count stays low, small enough that
#: several concurrent uploads cannot add up to anything the droplet notices.
CHUNK_BYTES = 1024 * 1024


class UploadRejected(ValueError):
    """The upload cannot be stored. The message is shown to the operator."""


async def save_upload(
    upload: UploadFile,
    *,
    directory: Path,
    allowed_types: dict[str, str],
    max_bytes: int,
    verify_image: bool = True,
) -> Path:
    """Store one upload under a generated name and return where it went.

    Raises :class:`UploadRejected` for anything the app does not take -- wrong
    type, over the size limit, empty, or not decodable as an image -- leaving
    nothing behind on disk. Pass ``verify_image=False`` for a non-image upload.
    """
    suffix = allowed_types.get(upload.content_type or "")
    if suffix is None:
        raise UploadRejected(
            f"{upload.filename}: unsupported type {upload.content_type!r}. "
            f"Use {_readable(allowed_types)}."
        )

    limit_mb = max_bytes // (1024 * 1024)
    if upload.size is not None and upload.size > max_bytes:
        raise UploadRejected(
            f"{upload.filename} is {upload.size // (1024 * 1024)} MB, over the "
            f"{limit_mb} MB limit."
        )

    directory.mkdir(parents=True, exist_ok=True)
    # Generated name: never trust a client-supplied filename on disk.
    target = directory / f"{uuid.uuid4().hex}{suffix}"

    written = 0
    try:
        with target.open("wb") as handle:
            while chunk := await upload.read(CHUNK_BYTES):
                written += len(chunk)
                # size is advisory -- a chunked request may not have set it.
                if written > max_bytes:
                    raise UploadRejected(
                        f"{upload.filename} is over the {limit_mb} MB limit."
                    )
                handle.write(chunk)

        if written == 0:
            raise UploadRejected(f"{upload.filename} is empty.")

        if verify_image:
            await asyncio.to_thread(_verify_image, target, upload.filename)
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    return target


def _verify_image(path: Path, filename: str | None) -> None:
    """Refuse anything Pillow will not open.

    ``content_type`` is whatever the client put in the multipart part, so it
    is a statement of intent rather than a fact. An empty file or a text file
    labelled ``image/png`` used to be stored, and an author photo that cannot
    be decoded is worse than one that was never uploaded: the rotation orders
    by ``last_used``, and the counters only advance after a successful post,
    so a file that fails to render stays at the front of the queue and every
    card for that author quietly loses its photo.

    Synchronous, called through to_thread -- verify() walks the whole file.
    SyntaxError is in the list because that is what Pillow's PNG reader raises
    for a damaged chunk (a bad CRC, an unknown chunk id); without it a photo
    with one flipped byte was a 500 rather than this message.
    """
    try:
        with Image.open(path) as probe:
            probe.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise UploadRejected(
            f"{filename}: not a readable image ({exc})."
        ) from exc


def discard(paths: list[str]) -> None:
    """Remove files saved earlier in a batch that has since failed.

    Without this a rejected second image leaves the first one on disk with
    nothing referencing it, and nothing that ever cleans it up.
    """
    for raw in paths:
        try:
            Path(raw).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not remove the orphaned upload %s: %s", raw, exc)


def _readable(allowed_types: dict[str, str]) -> str:
    names = sorted({suffix.lstrip(".").upper() for suffix in allowed_types.values()})
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + f" or {names[-1]}"
