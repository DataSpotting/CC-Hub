"""Shared Jinja2 environment.

Lives in its own module so routes and services can import the same configured
instance without importing ``app.main`` (which would be circular).
"""

from __future__ import annotations

import os

from fastapi.templating import Jinja2Templates

from app.config import PROJECT_ROOT, settings
from app.timeutils import format_local, format_local_input, humanize_delta
from services import post_kinds

templates = Jinja2Templates(directory=str(PROJECT_ROOT / "templates"))

templates.env.filters["localtime"] = format_local
templates.env.filters["localinput"] = format_local_input
templates.env.filters["relative"] = humanize_delta

templates.env.globals["app_timezone"] = settings.app_timezone
templates.env.globals["dry_run"] = settings.dry_run
# The other two apps, linked from the header; blank hides a link.
templates.env.globals["metrics_url"] = settings.metrics_url.rstrip("/")
templates.env.globals["curator_url"] = settings.curator_origin.rstrip("/")


STATIC_ROOT = PROJECT_ROOT / "static"


def static_url(path: str) -> str:
    """``/static/<path>`` with the file's modified time as a version.

    Nginx serves /static/ with ``expires 7d``, so a browser keeps the CSS it
    already has for a week after a deploy -- new HTML against old styles. The
    version changes the URL when the file changes and not otherwise, so caching
    still works.
    """
    try:
        version = int(os.stat(STATIC_ROOT / path).st_mtime)
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={version}"


templates.env.globals["static_url"] = static_url


def _ollama_on() -> bool:
    """Whether the Ollama buttons (A/B wording, meme ideas) are shown at all."""
    return bool(settings.ollama_url.strip())


templates.env.globals["ollama_on"] = _ollama_on

# One answer to "what kind of post is this", for every list that shows it.
templates.env.globals["kind_of_scheduled"] = post_kinds.kind_of_scheduled
templates.env.globals["kind_of_published"] = post_kinds.kind_of_published
