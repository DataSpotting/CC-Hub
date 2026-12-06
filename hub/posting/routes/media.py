"""Serving media files.

In production Nginx serves ``/media/generated/`` directly and never reaches
this router for it (see deploy/docker/nginx.conf); everything else under
``/media/`` comes here, behind the login. It exists so the app is fully usable
in development, and as a fallback if the Nginx location is missing.

Generated cards are public: Instagram will later require media to be fetchable
from a public HTTPS URL, and gating it behind the session cookie would make
that impossible. Uploads and author photos stay behind the login.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from hub.posting.config import settings
from hub.posting.security import require_login

logger = logging.getLogger(__name__)
router = APIRouter(tags=["media"])

_LIBRARY_FILE = re.compile(r"^[0-9a-f]{32}\.jpg$")


def _resolve(root: Path, relative: str) -> Path:
    """Resolve a path inside root, refusing anything that escapes it."""
    root = root.resolve()
    candidate = (root / relative).resolve()

    # The containment check is the point: without it, "../../.env" would be
    # served to anyone who asked.
    if not candidate.is_relative_to(root):
        raise HTTPException(status_code=404, detail="Not found")

    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Not found")

    return candidate


@router.get("/media/generated/{filename:path}")
async def generated_media(filename: str):
    """Rendered quote cards. Public by design -- see the module docstring."""
    return FileResponse(_resolve(settings.generated_dir, filename))


@router.get("/media/authors/{path:path}")
async def author_media(path: str, _user: str = Depends(require_login)):
    return FileResponse(_resolve(settings.author_images_dir, path))


@router.get("/media/library/{filename}")
async def library_media(filename: str, _user: str = Depends(require_login)):
    # A bare generated name only: nothing in a subfolder (an upload still being
    # taken in waits in one) is a library photo.
    if not _LIBRARY_FILE.match(filename):
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(_resolve(settings.library_dir, filename))


@router.get("/media/uploads/{filename:path}")
async def uploaded_media(filename: str, _user: str = Depends(require_login)):
    return FileResponse(_resolve(settings.uploads_dir, filename))
