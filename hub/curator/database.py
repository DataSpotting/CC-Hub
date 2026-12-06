"""Async engine and session factory for the curator's tables.

In the hub the curator's tables live in the one PostgreSQL database beside the
posting app's, prefixed ``curator_``. Alembic owns the schema (``alembic upgrade
head`` from the repository root), as it does the posting app's: the SQLite
edition's in-place upgrade, retired-column drops and file backups are gone, and
CC-NewsCurator keeps them for the standalone app.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from hub.curator.config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> AsyncEngine:
    return create_async_engine(
        url,
        pool_pre_ping=True,
        # Every datetime in the database is naive UTC; CURRENT_TIMESTAMP
        # defaults follow the session's zone, so the session is UTC.
        connect_args={"server_settings": {"timezone": "UTC"}},
    )


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def configure(url: str | None = None) -> async_sessionmaker[AsyncSession]:
    """(Re)bind the module's engine. Tests call this with the test database's URL."""
    global _engine, _sessionmaker
    _engine = make_engine(url or get_settings().database_url)
    _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _sessionmaker


def sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        return configure()
    return _sessionmaker


def engine() -> AsyncEngine:
    if _engine is None:
        configure()
    assert _engine is not None
    return _engine


class SchemaMissing(RuntimeError):
    pass


async def init_db() -> list[str]:
    """Check the curator's tables exist; they are made by Alembic, never here.

    Creating them here as well would leave Alembic with tables it did not make,
    and its next ``upgrade`` would fail on "already exists". Returns an empty
    list, kept so the callers' log line reads as before.
    """
    from hub.curator import models  # noqa: F401  (registers the tables)

    async with engine().connect() as conn:
        present = set(await conn.run_sync(lambda sync: inspect(sync).get_table_names()))
    missing = sorted(set(Base.metadata.tables) - present)
    if missing:
        raise SchemaMissing(
            f"The curator's tables are missing ({', '.join(missing)}). "
            "Run `alembic upgrade head` from the repository root."
        )
    return []


async def dispose() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency."""
    async with sessionmaker()() as session:
        yield session
