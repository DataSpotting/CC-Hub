"""Login and logout."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.security import (
    clear_session_cookie,
    current_user,
    issue_session_token,
    set_session_cookie,
    verify_password,
)
from app.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])


def _safe_next(value: str | None) -> str:
    """Only allow same-site relative redirects, so ?next= can't be used to
    bounce someone to another host after they log in.

    Anything suspicious collapses to "/" rather than being sanitised: there is
    no legitimate reason for a next URL here to be anything but a local path.
    """
    if not value or not value.startswith("/"):
        return "/"
    # Protocol-relative ("//evil.com") parses with an empty scheme, and browsers
    # normalise backslashes to slashes -- so "/\evil.com" can become "//evil.com".
    if value.startswith("//") or "\\" in value:
        return "/"
    # Control characters can split headers or confuse URL parsers.
    if any(ch < " " or ch == "\x7f" for ch in value):
        return "/"
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    return value


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str = "/"):
    if current_user(request):
        return RedirectResponse(_safe_next(next), status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request, "login.html", {"next_url": _safe_next(next), "error": None}
    )


@router.post("/login")
async def login_submit(
    request: Request,
    password: str = Form(...),
    next: str = Form("/"),
):
    destination = _safe_next(next)

    if not verify_password(password):
        client = request.client.host if request.client else "unknown"
        logger.warning("Failed login attempt from %s", client)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"next_url": destination, "error": "Incorrect password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    response = RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response, issue_session_token())
    return response


@router.post("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    clear_session_cookie(response)
    return response
