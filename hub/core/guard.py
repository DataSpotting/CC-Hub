"""The hub's one guard: which hosts it answers, which posts it takes, and one login.

Outermost in ``hub.main``, so it covers every part alike:

- **Host.** Only ``localhost``/``127.0.0.1`` or an address in ``ALLOWED_HOSTS``, matched whole,
  port included, as the browser sends it (``192.168.1.208:8001``). This is the curator's guard
  against DNS rebinding, now for the whole hub: a page on any site the operator has open can
  make the browser ask a home address, and a rebinding name can read the answer.
- **Origin.** A POST (or any other unsafe method) that names an Origin or Referer must name
  this Host exactly, port included; a scheme is not compared, so an https Referer from the
  same address counts. The hub's own calls to itself (metrics pulling, the curator handing a
  post over) send neither, and go to 127.0.0.1.
- **Login.** Posting's (Argon2, its throttle, its ``smp_session`` cookie) is the hub's: the
  curator and the metrics dashboard need the same cookie. A page asked for without it is sent
  to posting's ``/login?next=``; a POST or an ``/api/`` call gets a 401, never a redirect,
  since a redirected POST loses its form. Posting checks its own routes itself, as before.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from urllib.parse import urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _host_name(claimed: str) -> str | None:
    try:
        return urlsplit(f"//{claimed}").hostname
    except ValueError:
        return None


def host_allowed(claimed: str, allowed: Iterable[str]) -> bool:
    """``claimed`` is the Host header as sent; only a local name, or a listed host:port."""
    claimed = claimed.strip().lower()
    return _host_name(claimed) in LOCAL_HOSTS or claimed in allowed


def same_origin(request: Request) -> bool:
    """False when an Origin or Referer names a site other than this Host."""
    claimed = request.headers.get("origin") or request.headers.get("referer")
    if claimed is None:
        return True  # not a browser's cross-site form: browsers send Origin on every one
    try:
        return urlsplit(claimed).netloc.lower() == (request.headers.get("host") or "").lower()
    except ValueError:
        return False


class HubGuard:
    """ASGI middleware applying the checks above.

    ``protected`` are the mount prefixes that need the login here (``/curator``, ``/metrics``);
    ``open_paths`` are the addresses under them that do not: the health checks, the static
    files, and the curator's export, which checks its own token.
    """

    def __init__(self, app: ASGIApp, *, allowed_hosts: Callable[[], Iterable[str]],
                 logged_in: Callable[[Request], bool], protected: tuple[str, ...],
                 open_paths: tuple[str, ...] = (), login_path: str = "/login") -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.logged_in = logged_in
        self.protected = protected
        self.open_paths = open_paths
        self.login_path = login_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        if not host_allowed(request.headers.get("host") or "", set(self.allowed_hosts())):
            await PlainTextResponse("This hub only answers on localhost or ALLOWED_HOSTS.",
                                    status_code=403)(scope, receive, send)
            return
        if request.method not in SAFE_METHODS and not same_origin(request):
            await PlainTextResponse("Cross-site request refused.", status_code=403)(scope, receive, send)
            return
        if self._needs_login(scope["path"]) and not self.logged_in(request):
            await self._refuse(request)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _needs_login(self, path: str) -> bool:
        # The bare prefix ("/curator") is only the hub's redirect to "/curator/", guarded there.
        if not any(path.startswith(p + "/") for p in self.protected):
            return False
        return not any(path.startswith(p) for p in self.open_paths)

    def _refuse(self, request: Request):
        path = request.url.path
        part_api = any(path.startswith(p + "/api/") for p in self.protected)
        if request.method in ("GET", "HEAD") and not part_api:
            here = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"{self.login_path}?{urlencode({'next': here})}", status_code=303)
        return PlainTextResponse("Log in first.", status_code=401)
