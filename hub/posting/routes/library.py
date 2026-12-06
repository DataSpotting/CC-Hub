"""The photo library page and the API its pickers use.

The page works without JavaScript (upload, rename, delete are plain forms);
the pickers on Compose, the edit page and in the meme maker read the JSON
list and fetch the file itself, so a picked photo reaches a post as an
ordinary upload. See services/library.py.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.database import get_db
from hub.posting.redirects import see_other
from hub.posting.routes.posts import ALLOWED_IMAGE_TYPES
from hub.posting.security import require_login
from hub.posting.services import library
from hub.posting.templating import templates
from hub.posting.uploads import UploadRejected, save_upload

logger = logging.getLogger(__name__)
router = APIRouter(tags=["library"])

#: Photos added in one go from the page.
MAX_BATCH = 20


def _incoming_dir() -> Path:
    # An upload waits here only while it is normalised into the library.
    return settings.library_dir / "incoming"


async def _keep_uploads(db: AsyncSession, uploads: list) -> tuple[list, int, list[str]]:
    """Keep each uploaded photo; return the photos, how many were new, and
    the problems. One bad file does not stop the others."""
    photos, added, problems = [], 0, []
    for upload in uploads[:MAX_BATCH]:
        if not upload or not getattr(upload, "filename", ""):
            continue
        try:
            source = await save_upload(
                upload,
                directory=_incoming_dir(),
                allowed_types=ALLOWED_IMAGE_TYPES,
                max_bytes=settings.max_upload_mb * 1024 * 1024,
            )
        except UploadRejected as exc:
            problems.append(str(exc))
            continue
        try:
            kept = await library.keep(db, source, library.name_from_filename(upload.filename))
        except library.LibraryError as exc:
            problems.append(str(exc))
            continue
        finally:
            source.unlink(missing_ok=True)
        photos.append(kept.photo)
        added += kept.added
    if len(uploads) > MAX_BATCH:
        problems.append(f"Only the first {MAX_BATCH} photos were added; add the rest in another go.")
    return photos, added, problems


def _summary(added: int, total: int) -> str:
    already = total - added
    parts = [f"{added} photo{'' if added == 1 else 's'} added"]
    if already:
        parts.append(f"{already} already in the library")
    return ", ".join(parts) + "."


# --- The page ---------------------------------------------------------------


@router.get("/library", response_class=HTMLResponse)
async def library_page(
    request: Request,
    q: str = "",
    page: int = 0,
    message: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    page = max(0, page)
    photos, matching = await library.search(db, q[:100], offset=page * library.PAGE_SIZE)
    count, size = await library.count(db)
    return templates.TemplateResponse(
        request,
        "library.html",
        {
            "photos": [library.public(p) for p in photos],
            "matching": matching,
            "count": count,
            "size_mb": size / (1024 * 1024),
            "max_photos": library.MAX_PHOTOS,
            "q": q,
            "page": page,
            "more": (page + 1) * library.PAGE_SIZE < matching,
            "message": message,
            "error": error,
            "max_upload_mb": settings.max_upload_mb,
        },
    )


@router.post("/library/upload")
async def upload_photos(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    form = await request.form()
    uploads = form.getlist("photos")
    photos, added, problems = await _keep_uploads(db, uploads)
    if not photos and not problems:
        return see_other("/library", error="Choose a photo to add.")
    return see_other(
        "/library",
        message=_summary(added, len(photos)) if photos else None,
        error=" ".join(problems) or None,
    )


@router.post("/library/{photo_id}/rename")
async def rename_photo(
    photo_id: int, request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    form = await request.form()
    photo = await library.rename(db, photo_id, str(form.get("name") or ""))
    if photo is None:
        return see_other("/library", error="That photo is no longer in the library.")
    return see_other("/library", message=f"Renamed to “{photo.name}”.")


@router.post("/library/{photo_id}/delete")
async def delete_photo(photo_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    if not await library.remove(db, photo_id):
        return see_other("/library", error="That photo is no longer in the library.")
    return see_other("/library", message="Deleted. Posts that used it keep their own copy.")


# --- For the pickers --------------------------------------------------------


@router.get("/api/library")
async def list_photos(
    q: str = "", page: int = 0, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    page = max(0, page)
    photos, matching = await library.search(db, q[:100], offset=page * library.PAGE_SIZE)
    return {
        "photos": [library.public(p) for p in photos],
        "total": matching,
        "more": (page + 1) * library.PAGE_SIZE < matching,
    }


@router.post("/api/library")
async def add_photos(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    form = await request.form()
    uploads: list[UploadFile] = form.getlist("photos")
    name = str(form.get("name") or "").strip()
    photos, added, problems = await _keep_uploads(db, uploads)
    if name and len(photos) == 1 and added:
        # Named in the meme maker; a photo already kept keeps its name.
        await library.rename(db, photos[0].id, name)
    if not photos:
        return JSONResponse({"error": " ".join(problems) or "Choose a photo to add."}, status_code=400)
    return JSONResponse(
        {
            "ok": True,
            "photos": [library.public(p) for p in photos],
            "message": _summary(added, len(photos)),
            "problems": problems,
        },
        status_code=201,
    )


@router.post("/api/library/{photo_id}/used")
async def photo_used(photo_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    """Picked for a post or a meme: it moves to the front of the picker."""
    if not await library.mark_used(db, photo_id):
        return JSONResponse({"error": "No such photo."}, status_code=404)
    return {"ok": True}
