"""Meme templates from Imgflip and Memegen, for the meme maker.

The meme itself is drawn in the browser (static/js/meme_maker.js) and joins a
post as an ordinary photo upload, like the photo editor's output. Pictures of
the operator's own to make memes from are library photos (app/routes/library.py);
nothing is stored here.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse

from app.security import require_login
from services import meme_catalog

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/memes", tags=["memes"])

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
