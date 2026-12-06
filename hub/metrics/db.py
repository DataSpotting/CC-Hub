"""Connections. The metrics app is the only writer to its tables.

They are in their own PostgreSQL schema in the hub's database; each connection's
``search_path`` names it first, so the hand-written SQL needs no prefix. ``public``
follows it for the extensions (citext's comparison operators are found through
the path: without it a citext column would compare as plain text).
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .config import Settings, get_settings


def server_settings(s: Settings) -> dict[str, str]:
    # Every datetime stored is naive UTC, as before; the session's zone is UTC so
    # now() and CURRENT_TIMESTAMP agree with it.
    return {"timezone": "UTC", "search_path": f"{s.metrics_db_schema}, public"}


def make_engine(settings: Settings | None = None) -> AsyncEngine:
    s = settings or get_settings()
    return create_async_engine(s.database_url, pool_pre_ping=True,
                               connect_args={"server_settings": server_settings(s)})
