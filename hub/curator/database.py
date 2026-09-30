"""Async SQLite engine and session factory.

SQLite rather than the posting app's MySQL: this is a single-user desktop
program, and SQLite needs no server to install or keep running on Windows.
The posting app's "never SQLite" rule is about RAND(), native ENUM/JSON and
its UPDATE-based claim, none of which this package uses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import event, inspect
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateColumn

from curator.config import get_settings


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> AsyncEngine:
    engine = create_async_engine(url)

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        # SQLite ignores foreign keys unless asked, per connection.
        cursor.execute("PRAGMA foreign_keys=ON")
        # WAL lets the web page read while a scoring run is writing, instead
        # of the page failing with "database is locked".
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def configure(url: str | None = None) -> async_sessionmaker[AsyncSession]:
    """(Re)bind the module's engine. Tests call this with a temp-file URL."""
    global _engine, _sessionmaker
    settings = get_settings()
    if url is None:
        settings.curator_db_path.parent.mkdir(parents=True, exist_ok=True)
        url = settings.database_url
    _engine = make_engine(url)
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


async def init_db() -> list[str]:
    """Create missing tables, then add missing columns and indexes. Idempotent.

    Returns what the upgrade added, for the log.
    """
    from curator import models  # noqa: F401  (registers the tables)

    async with engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        return await conn.run_sync(_upgrade_schema)


def _upgrade_schema(sync_conn) -> list[str]:
    """Bring an existing database file up to the models, additively.

    ``create_all`` creates missing tables but never alters one that exists, and
    the operator's database has been in use since Phase 1. So a column the
    models have and the file lacks is added here (``ALTER TABLE ... ADD
    COLUMN``), as is a missing index. Only additive changes, and only ones
    SQLite can make in place: a new column must be nullable or have a server
    default, and cannot be unique or a key. Anything else is a real migration
    and fails loudly rather than half-applying.
    """
    inspector = inspect(sync_conn)
    added: list[str] = []
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            if column.primary_key or column.unique or (
                not column.nullable and column.server_default is None
            ):
                raise RuntimeError(
                    f"{table.name}.{column.name} cannot be added in place; "
                    "it needs a real migration."
                )
            ddl = CreateColumn(column).compile(dialect=sync_conn.dialect)
            sync_conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN {ddl}')
            added.append(f"{table.name}.{column.name}")
        for index in table.indexes:
            index.create(sync_conn, checkfirst=True)
    return added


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
