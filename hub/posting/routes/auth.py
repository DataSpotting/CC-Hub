"""Login and logout."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from hub.posting.security import (
    clear_session_cookie,
    current_user,
    issue_session_token,
    login_throttle,
    require_login,
    set_session_cookie,
    verify_password,
)
from hub.posting.templating import templates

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
    client = request.client.host if request.client else "unknown"

    # Checked before the password so a locked-out client cannot keep guessing,
    # and so it does not cost an Argon2 verification to tell them no.
    wait = login_throttle.retry_after(client)
    if wait is not None:
        logger.warning("Login from %s is locked out for another %ss", client, wait)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "next_url": destination,
                "error": (
                    f"Too many failed attempts. Try again in {wait} seconds."
                ),
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(wait)},
        )

    if not verify_password(password):
        login_throttle.record_failure(client)
        logger.warning("Failed login attempt from %s", client)
        return templates.TemplateResponse(
            request,
            "login.html",
            {"next_url": destination, "error": "Incorrect password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    login_throttle.clear(client)
    response = RedirectResponse(destination, status_code=status.HTTP_303_SEE_OTHER)
    set_session_cookie(response, issue_session_token(), secure=request.url.scheme == "https")
    return response


@router.post("/logout")
async def logout(_user: str = Depends(require_login)):
    """Only for a session that is logged in. The cookie is SameSite=Lax, so a
    form on another site posts here without it -- and, with no login needed,
    logged the operator out from a page they merely visited."""
    response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    clear_session_cookie(response)
    return response
