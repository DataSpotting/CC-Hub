"""Shared Jinja2 environment.

Lives in its own module so routes and services can import the same configured
instance without importing ``app.main`` (which would be circular).
"""

from __future__ import annotations

from fastapi.templating import Jinja2Templates

from app.config import PROJECT_ROOT, settings
from app.timeutils import format_local, format_local_input, humanize_delta

templates = Jinja2Templates(directory=str(PROJECT_ROOT / "templates"))

templates.env.filters["localtime"] = format_local
templates.env.filters["localinput"] = format_local_input
templates.env.filters["relative"] = humanize_delta

templates.env.globals["app_timezone"] = settings.app_timezone
templates.env.globals["dry_run"] = settings.dry_run
