"""GIF search for the GIF picker on Compose and the edit page.

The chosen GIF joins the post as an ordinary photo upload in the browser, so
this stores nothing; see services/gif_catalog.py.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse

from hub.posting.security import require_login
from hub.posting.services import gif_catalog

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/gifs", tags=["gifs"])


@router.get("/search")
async def search_gifs(q: str = "", offset: int = 0, _user: str = Depends(require_login)):
    """GIFs matching ``q`` (the trending ones when blank), a page at a time."""
    try:
        gifs, following = await gif_catalog.search(q, offset)
    except gif_catalog.NotConfigured as exc:
        return JSONResponse({"error": str(exc), "configured": False}, status_code=503)
    except gif_catalog.GifUnavailable as exc:
        return JSONResponse({"error": str(exc), "configured": True}, status_code=502)
    except Exception:
        logger.exception("GIF search failed")
        return JSONResponse({"error": "The GIF search failed.", "configured": True}, status_code=502)
    return {"gifs": [g.public() for g in gifs], "next": following, "configured": True}


@router.get("/status")
async def gif_status(_user: str = Depends(require_login)):
    """Whether the search is set up, so the page can say so before it is opened."""
    return {"configured": gif_catalog.configured()}


@router.get("/{gif_id}/file")
async def gif_file(gif_id: str, _user: str = Depends(require_login)):
    """A GIF's file, fetched for the browser and not kept."""
    try:
        data = await gif_catalog.fetch_gif(gif_id)
    except gif_catalog.NotConfigured as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except gif_catalog.GifUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    except Exception:
        logger.exception("Fetching the GIF %s failed", gif_id)
        return JSONResponse({"error": "The GIF could not be fetched."}, status_code=502)
    return Response(
        content=data,
        media_type="image/gif",
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )
