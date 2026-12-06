"""The hub: posting, the curator and metrics as one process.

``uvicorn hub.main:app``. Each part is still the app it was, mounted:

- ``/curator/...`` the curator (``hub.curator.web.app``);
- ``/metrics/...`` the metrics dashboard (``hub.metrics.web.create_app``);
- everything else the posting app (``hub.posting.main.app``), at the root for now.

Mounted rather than turned into routers: each part keeps its own middleware, error
handlers and static files, and its tests run it on its own exactly as before. A part's
addresses carry its prefix through ``hub.core.mount``.

One guard covers them all (``hub.core.guard``): the hosts it answers, cross-site posts, and
posting's login, which is now the curator's and the dashboard's too.

Starlette does not run a mounted app's lifespan, so this one runs all three, in order:
posting (scheduler, advisory lock, reclaim), then the curator (its scheduler), then the
metrics pull loop as a task of its own. They stop in the reverse order.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import RedirectResponse
from starlette.routing import Mount, Route

from hub.core.guard import HubGuard
from hub.core.mount import CURATOR_PREFIX, METRICS_PREFIX
from hub.curator.web import app as curator_app
from hub.metrics import run as metrics_run
from hub.metrics import schema as metrics_schema
from hub.metrics.config import get_settings as metrics_settings
from hub.metrics.db import make_engine as metrics_engine
from hub.metrics.web.app import create_app as create_metrics_app
from hub.posting.config import settings as posting_settings
from hub.posting.main import app as posting_app
from hub.posting.security import current_user

log = logging.getLogger(__name__)

#: Reached without the login: health checks, the files the pages load, and the curator's
#: export, which checks its own token (the metrics part calls it unattended).
OPEN_PATHS = (
    f"{CURATOR_PREFIX}/healthz", f"{CURATOR_PREFIX}/static/", f"{CURATOR_PREFIX}/api/export/",
    f"{METRICS_PREFIX}/healthz", f"{METRICS_PREFIX}/static/",
)


def _report_crash(task: asyncio.Task) -> None:
    # The pull loop only ends by being cancelled; anything else is a bug worth a loud line,
    # but never a reason to take posting down with it.
    if not task.cancelled() and task.exception() is not None:
        log.error("The metrics pull loop stopped", exc_info=task.exception())


def build(*, metrics=None, pull_loop: bool = True) -> Starlette:
    """The hub's app. Tests pass their own metrics settings, and leave the pull loop out."""
    settings = metrics or metrics_settings()
    metrics_app = create_metrics_app(settings)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(posting_app.router.lifespan_context(posting_app))
            await stack.enter_async_context(curator_app.router.lifespan_context(curator_app))
            await stack.enter_async_context(metrics_app.router.lifespan_context(metrics_app))
            if pull_loop:
                # Checked here as well as in serve(): missing tables stop the hub from starting,
                # as they stopped the metrics container, rather than failing in a task unseen.
                engine = metrics_engine(settings)
                try:
                    await metrics_schema.check(engine, settings.metrics_db_schema)
                finally:
                    await engine.dispose()
                task = asyncio.create_task(metrics_run.serve(settings), name="metrics-pull")
                task.add_done_callback(_report_crash)
                stack.push_async_callback(_cancel, task)
            yield

    return Starlette(
        routes=[
            # "/curator" alone would otherwise fall through to posting's 404.
            Route(CURATOR_PREFIX, _to_slash),
            Route(METRICS_PREFIX, _to_slash),
            Mount(CURATOR_PREFIX, app=curator_app),
            Mount(METRICS_PREFIX, app=metrics_app),
            Mount("", app=posting_app),  # last: it takes every address the others do not
        ],
        lifespan=lifespan,
        middleware=[Middleware(
            HubGuard,
            allowed_hosts=lambda: posting_settings.allowed_host_set,
            logged_in=lambda request: current_user(request) is not None,
            protected=(CURATOR_PREFIX, METRICS_PREFIX),  # posting checks its own routes
            open_paths=OPEN_PATHS,
        )],
    )


async def _to_slash(request):
    return RedirectResponse(request.url.path + "/", status_code=307)


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # already logged by _report_crash
        pass


app = build()
