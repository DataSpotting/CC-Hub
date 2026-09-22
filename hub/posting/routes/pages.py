"""HTML pages.

The dashboard body is filled in once the posting service exists; for now this
carries the protected app shell.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from app.security import require_login
from app.templating import templates

router = APIRouter(tags=["pages"])


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, _user: str = Depends(require_login)):
    return templates.TemplateResponse(request, "dashboard.html", {})
