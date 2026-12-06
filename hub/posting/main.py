"""FastAPI application entry point."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from hub.posting import database
from hub.posting.config import PACKAGE_DIR, settings
from hub.posting.database import dispose_engine
from hub.posting.routes import (
    auth,
    automation,
    calendar_view,
    credentials,
    curator,
    export,
    gifs,
    library,
    media,
    memes,
    pages,
    post_edit,
    posts,
    quotes,
    results,
    tests,
)
from hub.posting.security import LoginRedirect, login_redirect_response, require_login
from hub.posting.services import automation_service
from hub.posting.services import library as library_service
from hub.posting.services.scheduler_service import scheduler_service

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    missing = settings.missing_secrets()
    if missing:
        raise RuntimeError(
            "Missing required secrets: "
            + ", ".join(missing)
            + ". Generate them with: python scripts/gen_secrets.py"
        )
    hash_problem = settings.admin_hash_problem()
    if hash_problem:
        raise RuntimeError(hash_problem)

    settings.ensure_media_dirs()

    if settings.dry_run:
        logger.warning("DRY_RUN is on -- posts are logged, never sent.")

    # Rebuilds one-shot jobs for every pending post from the database. There
    # is no poll loop; see services/scheduler_service.py.
    await scheduler_service.start()

    # After start(), which has already rehydrated: the managed series exists by
    # now if it was going to, so this only has to repair the case where it did
    # not. Never fatal -- a configuration the operator can fix from the page
    # must not be able to stop the app from booting.
    try:
        await automation_service.reconcile()
    except Exception:
        logger.exception("Could not reconcile the quote schedule at startup.")

    # Meme templates kept before the photo library existed move into it, once.
    try:
        # Looked up at call time, so the tests' sessionmaker applies.
        async with database.SessionLocal() as session:
            await library_service.absorb_meme_templates(session)
    except Exception:
        logger.exception("Could not move the old meme templates into the library.")

    yield

    await scheduler_service.stop()
    await dispose_engine()
    logger.info("Shutdown complete.")


app = FastAPI(
    title="Social Media Automation Dashboard",
    version="0.1.0",
    lifespan=lifespan,
    # The UI is the product here; the generated API docs are a dev convenience,
    # served by the two routes below behind the login rather than by FastAPI,
    # which would publish the whole route list -- curator API included.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")


@app.exception_handler(LoginRedirect)
async def _handle_login_redirect(request: Request, exc: LoginRedirect):
    """Browser hit a protected page while logged out -- send them to /login."""
    return login_redirect_response(exc.next_url)


@app.get("/openapi.json", include_in_schema=False)
async def openapi_schema(_user: str = Depends(require_login)):
    return JSONResponse(app.openapi())


@app.get("/api/docs", include_in_schema=False)
async def api_docs(_user: str = Depends(require_login)):
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} - API")


@app.get("/health", include_in_schema=False)
async def health():
    return JSONResponse({"status": "ok", "dry_run": settings.dry_run})


app.include_router(auth.router)
app.include_router(pages.router)
app.include_router(credentials.router)
app.include_router(posts.router)
app.include_router(calendar_view.router)
app.include_router(post_edit.router)
app.include_router(quotes.router)
app.include_router(automation.router)
app.include_router(media.router)
app.include_router(memes.router)
app.include_router(gifs.router)
app.include_router(library.router)
app.include_router(results.router)
app.include_router(tests.router)
app.include_router(curator.router)
app.include_router(export.router)
