"""Meme templates: pictures kept for making memes from, again and again.

The meme itself is drawn in the browser (static/js/meme_maker.js) and joins a
post as an ordinary photo upload, like the photo editor's output; all the
server keeps is the template pictures. Their names live in ``app_settings``
(``meme_templates``) and the files in ``media/memes/``, private like uploads.
An id is 32 hex characters and is matched before it is used, and a file is
only ever named from the stored record, never from the request.
"""

from __future__ import annotations

import logging
import re
import uuid

from fastapi import APIRouter, Depends, Form, Response, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.routes.posts import ALLOWED_IMAGE_TYPES
from app.security import require_login
from app.uploads import UploadRejected, discard, save_upload
from services import meme_catalog, settings_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/memes", tags=["memes"])

SETTING_KEY = "meme_templates"
MAX_TEMPLATES = 200
MAX_NAME = 60
_ID = re.compile(r"^[0-9a-f]{32}$")
_FILE = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp|gif)$")


async def load_templates(db: AsyncSession) -> list[dict]:
    """The stored templates, oldest first. A malformed entry is skipped, not
    allowed to break the list."""
    stored = await settings_service._read(db, SETTING_KEY) or {}
    out = []
    for item in stored.get("templates") or []:
        if (
            isinstance(item, dict)
            and _ID.match(str(item.get("id", "")))
            and _FILE.match(str(item.get("file", "")))
        ):
            out.append({"id": item["id"], "name": str(item.get("name") or "")[:MAX_NAME], "file": item["file"]})
    return out


def _public(item: dict) -> dict:
    return {"id": item["id"], "name": item["name"], "url": f"/media/memes/{item['file']}"}


@router.get("/templates")
async def list_templates(db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    return {"templates": [_public(t) for t in await load_templates(db)]}


@router.post("/templates")
async def add_template(
    image: UploadFile,
    name: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    templates = await load_templates(db)
    if len(templates) >= MAX_TEMPLATES:
        return JSONResponse(
            {"error": f"There are already {MAX_TEMPLATES} templates; delete some first."},
            status_code=400,
        )
    settings.ensure_media_dirs()
    try:
        saved = await save_upload(
            image,
            directory=settings.meme_templates_dir,
            allowed_types=ALLOWED_IMAGE_TYPES,
            max_bytes=settings.max_upload_mb * 1024 * 1024,
        )
    except UploadRejected as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not _FILE.match(saved.name):
        # save_upload's naming changed; refuse rather than store a name the
        # loader would then drop.
        discard([str(saved)])
        return JSONResponse({"error": "That picture could not be stored."}, status_code=500)

    item = {
        "id": uuid.uuid4().hex,
        "name": (name or "").strip()[:MAX_NAME] or "Untitled",
        "file": saved.name,
    }
    try:
        await settings_service._write(db, SETTING_KEY, {"templates": [*templates, item]})
    except Exception:
        discard([str(saved)])
        raise
    logger.info("Meme template %s saved", item["id"])
    return JSONResponse({"ok": True, "template": _public(item)}, status_code=201)


@router.post("/templates/{template_id}/delete")
async def delete_template(
    template_id: str, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    if not _ID.match(template_id):
        return JSONResponse({"error": "No such template."}, status_code=404)
    templates = await load_templates(db)
    match = next((t for t in templates if t["id"] == template_id), None)
    if match is None:
        return JSONResponse({"error": "No such template."}, status_code=404)
    await settings_service._write(
        db, SETTING_KEY, {"templates": [t for t in templates if t["id"] != template_id]}
    )
    discard([str(settings.meme_templates_dir / match["file"])])
    return {"ok": True}


# --- Imgflip and Memegen ---------------------------------------------------------

#: Results per page of the browser; the list is a few hundred at most.
CATALOG_PAGE = 48


@router.get("/catalog")
async def browse_catalog(q: str = "", page: int = 0, _user: str = Depends(require_login)):
    """Templates from Imgflip and Memegen matching ``q``, a page at a time."""
    cache = await meme_catalog.catalog()
    found = meme_catalog.search(list(cache.templates.values()), q[:100])
    page = max(0, page)
    start = page * CATALOG_PAGE
    return {
        "templates": [t.public() for t in found[start : start + CATALOG_PAGE]],
        "total": len(found),
        "more": start + CATALOG_PAGE < len(found),
        "errors": list(cache.errors.values()),
    }


@router.get("/catalog/{source}/{template_id}/image")
async def catalog_picture(source: str, template_id: str, _user: str = Depends(require_login)):
    """A template's picture, fetched for the browser and not kept."""
    template = await meme_catalog.lookup(source, template_id)
    if template is None:
        return JSONResponse({"error": "No such template."}, status_code=404)
    try:
        data, media_type = await meme_catalog.fetch_picture(template)
    except meme_catalog.TemplateUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception:
        logger.exception("Fetching the template %s failed", template.key)
        return JSONResponse({"error": "The template's picture could not be fetched."}, status_code=502)
    return Response(
        content=data,
        media_type=media_type,
        # The browser keeps it a day; the droplet keeps nothing.
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )
