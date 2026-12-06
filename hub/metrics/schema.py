"""The metrics tables: where their SQL is, and the check made at start-up.

They live in a PostgreSQL schema of their own (``metrics``), not prefixed in
``public`` like the curator's: the metrics app writes all of its SQL by hand,
and a schema lets those few hundred queries keep their table names unchanged.
The engine's ``search_path`` (``db.make_engine``) points them at it.

Alembic owns the schema, as it does the other parts' (``alembic upgrade head``
runs ``migrations/versions/0003_metrics.py``, which runs the SQL file below).
The tests build each test's tables from the same files with ``create``, in a
schema of their own.
"""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

SQL_DIR = Path(__file__).resolve().parents[2] / "migrations" / "sql"
_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class SchemaMissing(RuntimeError):
    pass


def valid_name(name: str) -> str:
    # The name goes into SQL as an identifier (CREATE SCHEMA, search_path), which
    # cannot be a bound parameter, so only plain lower-case names are allowed.
    if not _SCHEMA_NAME.match(name):
        raise ValueError(f"Not a usable schema name: {name!r} (lower-case letters, digits and _ only).")
    return name


def sql_files() -> list[Path]:
    """Every metrics SQL file, oldest first: what the Alembic revisions run, in order."""
    return sorted(SQL_DIR.glob("*_metrics*.sql"))


def statements(sql: str) -> list[str]:
    """Statements end with a semicolon at the end of a line; ``--`` lines are comments.

    asyncpg prepares each statement, so a file cannot be sent whole.
    """
    lines = [ln for ln in sql.splitlines() if not ln.lstrip().startswith("--")]
    parts = re.split(r";[ \t]*\n", "\n".join(lines) + "\n")
    return [p.strip() for p in parts if p.strip()]


async def create(conn: AsyncConnection, schema: str) -> None:
    """Make ``schema`` and every metrics table in it. For the tests."""
    name = valid_name(schema)
    await conn.execute(text(f"CREATE SCHEMA {name}"))
    await conn.execute(text(f"SET LOCAL search_path TO {name}, public"))
    for path in sql_files():
        for stmt in statements(path.read_text()):
            await conn.exec_driver_sql(stmt)


async def check(engine: AsyncEngine, schema: str) -> None:
    """Refuse to start without the tables: Alembic makes them, never the app."""
    async with engine.connect() as conn:
        found = (await conn.execute(text(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = :s AND table_name = 'source'"),
            {"s": schema})).scalar()
    if not found:
        raise SchemaMissing(
            f"The metrics tables are missing (schema {schema!r}). "
            "Run `alembic upgrade head` from the repository root.")
