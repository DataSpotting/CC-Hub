"""Addresses inside a part mounted under a prefix (``/curator``, ``/metrics``).

Each part was written as an app of its own at ``/``: its templates link to ``/posts`` and
its handlers redirect to ``/``. In the hub it is mounted under a prefix, which Starlette
puts in the request's ``root_path``. ``RootPathMiddleware`` (outermost in the part) keeps
that prefix for the request, and ``url`` / ``ROOT`` put it in front of the part's own
addresses. Run on its own (its tests), the prefix is empty and every address is as before.
"""
from __future__ import annotations

from contextvars import ContextVar

from starlette.routing import get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

_root: ContextVar[str] = ContextVar("hub_root_path", default="")

#: Where each part lives in the hub (``hub.main`` mounts them here), so a part can link to
#: another without a setting: posting at the root, the others under their prefixes.
POSTING_PREFIX = ""
CURATOR_PREFIX = "/curator"
METRICS_PREFIX = "/metrics"


def ROOT() -> str:  # upper case: read like a constant in templates, {{ ROOT() }}/posts
    """The current request's mount prefix: "" on its own, "/curator" in the hub."""
    return _root.get()


def url(path: str) -> str:
    """A part's own address (``/posts``), under its mount prefix.

    Anything else is left as it is: another site, a relative address, or one that already
    carries the prefix (a ``back`` field a page filled in from an address it was given).
    """
    root = _root.get()
    if not root or not path.startswith("/") or path.startswith("//"):
        return path
    if path == root or path.startswith((root + "/", root + "?", root + "#")):
        return path
    return root + path


def route_path(scope_or_request) -> str:
    """The path inside the part, prefix removed: what the part's own checks compare with."""
    scope = getattr(scope_or_request, "scope", scope_or_request)
    return get_route_path(scope)


class RootPathMiddleware:
    """Keep the request's ``root_path`` where ``url`` and ``ROOT`` can read it.

    A plain ASGI middleware, outermost, so the value is set before any of the part's
    ``@app.middleware("http")`` functions copy the context into their own tasks.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        token = _root.set(scope.get("root_path", "").rstrip("/"))
        try:
            await self.app(scope, receive, send)
        finally:
            _root.reset(token)
