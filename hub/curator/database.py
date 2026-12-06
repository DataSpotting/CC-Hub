"""Async SQLite engine and session factory.

SQLite rather than the posting app's MySQL: this is a single-user desktop
program, and SQLite needs no server to install or keep running on Windows.
The posting app's "never SQLite" rule is about RAND(), native ENUM/JSON and
its UPDATE-based claim, none of which this package uses.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy import event, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateColumn

from hub.curator.config import get_settings
from hub.curator.timeutils import utcnow

logger = logging.getLogger(__name__)

#: Columns the app no longer has, dropped from a database that still carries them.
#: A named list on purpose, never "any column the models lack": a typo, a rename
#: or an older checkout must not be able to delete data. Each entry says why.
DROPPED_COLUMNS: tuple[tuple[str, str], ...] = (
    # The model's own factuality guess: the outlet's outside rating replaced it.
    ("article_scores", "factuality"),
)
#: Tables the app no longer has, dropped the same way and for the same reason
#: named one by one.
DROPPED_TABLES: tuple[str, ...] = (
    # The subreddit boards: Reddit retired its feeds in 2026 and the source went.
    "trend_subreddits",
)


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


def _sqlite_file(url: str) -> Path | None:
    """The database file behind a SQLite URL, or None for memory or another kind."""
    parsed = make_url(url)
    if not parsed.drivername.startswith("sqlite") or not parsed.database:
        return None
    if parsed.database == ":memory:":
        return None
    return Path(parsed.database)


def drop_retired(path: Path) -> list[str]:
    """Drop the ``DROPPED_COLUMNS`` and ``DROPPED_TABLES`` a database file still
    has, after backing it up.

    A plain ``sqlite3`` connection, before the engine is used: the app is not
    running against the file yet. The backup is SQLite's own online copy, which
    is consistent even with a write-ahead log, and sits beside the database
    named ``<file>.bak-<UTC time>``. Nothing happens, and no backup is made, for
    a file that is missing or has none of them.
    """
    if not path.is_file():
        return []
    conn = sqlite3.connect(path)
    try:
        pending = [
            (table, column)
            for table, column in DROPPED_COLUMNS
            if column in {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        ]
        tables = [
            table
            for table in DROPPED_TABLES
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
        ]
        if not pending and not tables:
            return []
        # Only dropping a column needs a newer SQLite; DROP TABLE is ancient.
        if pending and sqlite3.sqlite_version_info < (3, 35, 0):
            raise RuntimeError(
                f"This Python's SQLite is {sqlite3.sqlite_version}; dropping "
                f"{pending[0][0]}.{pending[0][1]} needs 3.35 or newer. Install a newer "
                "Python (python.org builds bundle a recent SQLite)."
            )
        backup = path.with_name(f"{path.name}.bak-{utcnow():%Y%m%d-%H%M%S}")
        target = sqlite3.connect(backup)
        try:
            conn.backup(target)
        finally:
            target.close()
        done = []
        for table, column in pending:
            conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
            done.append(f"dropped {table}.{column} (backup: {backup.name})")
        for table in tables:
            conn.execute(f'DROP TABLE "{table}"')
            done.append(f"dropped table {table} (backup: {backup.name})")
        conn.commit()
        for line in done:
            logger.warning(line)
        return done
    finally:
        conn.close()


async def init_db() -> list[str]:
    """Create missing tables, then add missing columns and indexes. Idempotent.

    Returns what the upgrade changed, for the log.
    """
    from hub.curator import models  # noqa: F401  (registers the tables)

    changed: list[str] = []
    path = _sqlite_file(engine().url.render_as_string(hide_password=False))
    if path is not None:
        changed += await asyncio.to_thread(drop_retired, path)
    async with engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        changed += await conn.run_sync(_upgrade_schema)
    return changed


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
            ddl = f"{CreateColumn(column).compile(dialect=sync_conn.dialect)}{_references(column)}"
            sync_conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN {ddl}')
            added.append(f"{table.name}.{column.name}")
        for index in table.indexes:
            index.create(sync_conn, checkfirst=True)
    return added


def _references(column) -> str:
    """The column's foreign key as an inline ``REFERENCES`` clause.

    ``CreateColumn`` leaves foreign keys out (``create_all`` writes them as
    table constraints), so a column added in place lost its ``ON DELETE``.
    SQLite takes the clause on ``ADD COLUMN`` when the default is NULL, which
    every column added here is. Columns added before this keep no constraint.
    """
    for fk in column.foreign_keys:
        clause = f' REFERENCES "{fk.column.table.name}" ("{fk.column.name}")'
        if fk.ondelete:
            clause += f" ON DELETE {fk.ondelete}"
        return clause
    return ""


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
