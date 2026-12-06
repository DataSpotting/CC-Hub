"""Copying the three old apps' data into the hub's PostgreSQL, once, at the cutover.

``scripts/import_legacy.py`` is the command; this is the work, kept importable so the tests can
run it. The old databases are only ever **read**: the posting app's and the metrics app's MySQL
dumps are loaded into a throwaway MySQL (``deploy/docker/compose.import.yaml``), and the curator's
SQLite file is opened read-only. Nothing is written back.

How a row gets across:

- **Tables by name.** Posting's ``X`` becomes ``public.X``, the curator's ``X`` becomes
  ``public.curator_X`` (both apps had a ``published_posts``), metrics' ``X`` becomes
  ``metrics.X``. The target is the hub's schema as Alembic made it, read back from the database,
  so the import cannot disagree with the migrations.
- **Columns by name.** A column the old table has and the hub does not (one dropped since) is
  left behind and listed; one the hub has and the old table does not takes its default. A table
  with no counterpart (``alembic_version``, the curator's ``trend_subreddits``) is listed and
  skipped.
- **Values by the hub's column type**, not the source's: MySQL's ``TINYINT(1)`` and SQLite's 0/1
  become booleans, JSON stored as text is parsed (a SQL NULL stays NULL, a JSON ``null`` stays
  JSON), SQLite's date strings become datetimes, the curator's float32 embedding bytes become
  pgvector vectors, and a NUL character, which PostgreSQL text cannot hold, is dropped and
  counted.
- **Ids are kept**, so every link between rows (and between the parts: the curator's
  ``droplet_post_id`` is posting's ``scheduled_posts.id``) still holds, and each sequence is moved
  past the highest id afterwards.
- **One transaction.** Foreign keys are not checked while rows arrive
  (``session_replication_role = replica``, which needs the database's superuser, as the hub's
  user is), because self-references such as ``duplicate_of_id`` make any table order wrong;
  every foreign key is then checked by query and a broken one is reported. ``dry_run`` does it
  all and rolls back. A target that already holds rows is refused: import into a fresh
  database, before the hub's first start.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from array import array
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Table,
    Time,
    select,
    text,
)
from sqlalchemy.dialects.postgresql.base import ischema_names
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from hub.core.vector import Vector

log = logging.getLogger(__name__)

# Reflection names pgvector's type, so a vector column is read back as one (as migrations/env.py).
ischema_names["vector"] = Vector

BATCH = 1000

#: Tables the migrations fill (metrics' sources and shows, the rows its MySQL migrations
#: seeded, with the same ids). They do not count against "a fresh database", and when the old
#: database has the table its rows replace the seeded ones: they are the same rows, perhaps
#: since edited (a show's hashtag).
SEEDED = {"metrics.source", "metrics.youtube_show"}

#: The three parts: the hub's schema for each one's tables, and the prefix their names get.
PARTS = {
    "posting": ("public", ""),
    "curator": ("public", "curator_"),
    "metrics": ("metrics", ""),
}


# --- Sources -------------------------------------------------------------------------------


class Source:
    """An old database, read only."""

    def tables(self) -> list[str]:
        raise NotImplementedError

    def columns(self, table: str) -> list[str]:
        raise NotImplementedError

    def rows(self, table: str, columns: list[str]) -> Iterator[list[tuple]]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class SQLiteSource(Source):
    """The curator's database file. With ``scratch``, it is copied there first (with its
    ``-wal`` file, which holds the newest commits of a database in WAL mode) and the copy is
    read: SQLite cannot open a WAL database read-only from a read-only folder, and the old
    folder is mounted read-only. Either way it is opened ``mode=ro``: it cannot be changed."""

    def __init__(self, path: Path, scratch: Path | None = None):
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"No SQLite file at {path}")
        self.scratch = None
        if scratch is not None:
            self.scratch = Path(scratch)
            self.scratch.mkdir(parents=True, exist_ok=True)
            for suffix in ("", "-wal"):
                if Path(f"{path}{suffix}").is_file():
                    shutil.copy2(f"{path}{suffix}", self.scratch / f"legacy.db{suffix}")
            path = self.scratch / "legacy.db"
        self.db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)

    def tables(self) -> list[str]:
        rows = self.db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        return sorted(name for (name,) in rows)

    def columns(self, table: str) -> list[str]:
        return [row[1] for row in self.db.execute(f'PRAGMA table_info("{table}")')]

    def rows(self, table, columns):
        names = ", ".join(f'"{c}"' for c in columns)
        cursor = self.db.execute(f'SELECT {names} FROM "{table}"')
        while batch := cursor.fetchmany(BATCH):
            yield batch

    def close(self):
        self.db.close()
        if self.scratch is not None:
            shutil.rmtree(self.scratch, ignore_errors=True)


class MySQLSource(Source):
    """A MySQL database (``mysql://user@host:port/name``), streamed: an unbuffered cursor, so a
    big table never sits in memory whole. The password comes from ``password`` rather than the
    URL, so it need not appear on a command line."""

    def __init__(self, url: str, password: str = ""):
        import pymysql  # only the import needs a MySQL driver

        parts = urlsplit(url)
        if parts.scheme not in ("mysql", "mysql+pymysql") or not parts.path.strip("/"):
            raise ValueError(f"Not a MySQL address with a database name: {url!r}")
        self.name = parts.path.strip("/")
        self.db = pymysql.connect(
            host=parts.hostname or "127.0.0.1", port=parts.port or 3306,
            user=unquote(parts.username or "root"),
            password=password or unquote(parts.password or ""),
            database=self.name, charset="utf8mb4",
        )
        self._unbuffered = pymysql.cursors.SSCursor

    def tables(self):
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = %s AND table_type = 'BASE TABLE'", (self.name,))
            return sorted(name for (name,) in cursor.fetchall())

    def columns(self, table):
        with self.db.cursor() as cursor:
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                (self.name, table))
            return [name for (name,) in cursor.fetchall()]

    def rows(self, table, columns):
        names = ", ".join(f"`{c}`" for c in columns)
        with self.db.cursor(self._unbuffered) as cursor:
            cursor.execute(f"SELECT {names} FROM `{table}`")
            while batch := cursor.fetchmany(BATCH):
                yield batch

    def close(self):
        self.db.close()


# --- Values --------------------------------------------------------------------------------


class Unconvertible(ValueError):
    """A value the hub's column cannot take. The message names the table and column."""


@dataclass
class Counters:
    nul_dropped: int = 0


def _text(value: Any) -> str:
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).decode("utf-8")
    return value if isinstance(value, str) else str(value)


def _datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.combine(value, time())
    else:
        result = datetime.fromisoformat(_text(value).strip())
    # Stored naive UTC everywhere; an aware value is brought to it rather than trusted as is.
    return result.astimezone(UTC).replace(tzinfo=None) if result.tzinfo else result


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(_text(value).strip()[:10])


def _vector(value: Any) -> array:
    if isinstance(value, bytes | bytearray | memoryview):
        result = array("f")
        result.frombytes(bytes(value))
        return result
    if isinstance(value, str):
        return array("f", json.loads(value))
    return array("f", value)


def _without_nul(value: Any, counters: Counters) -> Any:
    """``value`` with every NUL character taken out of its strings, keys included: PostgreSQL's
    text and JSONB cannot hold one (MySQL and SQLite could)."""
    if isinstance(value, str):
        if "\x00" in value:
            counters.nul_dropped += 1
            return value.replace("\x00", "")
        return value
    if isinstance(value, list):
        return [_without_nul(item, counters) for item in value]
    if isinstance(value, dict):
        return {_without_nul(k, counters): _without_nul(v, counters) for k, v in value.items()}
    return value


def _json(counters: Counters) -> Callable[[Any], Any]:
    def as_json(value: Any) -> Any:
        if isinstance(value, bytes | bytearray | memoryview | str):
            value = json.loads(_text(value))
        # A JSON null stays one; a SQL NULL never reaches here (None is passed through).
        return JSON.NULL if value is None else _without_nul(value, counters)
    return as_json


def _boolean(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "t", "true", "y", "yes")
    return bool(value)


def converter(coltype: Any, counters: Counters) -> Callable[[Any], Any]:
    """How a source value becomes one the hub's column takes, chosen once per column."""
    if isinstance(coltype, Vector):
        return _vector
    if isinstance(coltype, JSON):
        return _json(counters)
    if isinstance(coltype, Boolean):
        return _boolean
    if isinstance(coltype, DateTime):
        return _datetime
    if isinstance(coltype, Date):
        return _date
    if isinstance(coltype, Time):
        return lambda v: v if isinstance(v, time) else time.fromisoformat(_text(v).strip())
    if isinstance(coltype, Integer):
        return int
    if isinstance(coltype, Float):
        return float
    if isinstance(coltype, Numeric):
        return lambda v: v if isinstance(v, Decimal) else Decimal(_text(v))
    if isinstance(coltype, LargeBinary):
        return lambda v: v.encode() if isinstance(v, str) else bytes(v)

    return lambda value: _without_nul(_text(value), counters)  # String, Text, CITEXT, the rest


# --- The import ----------------------------------------------------------------------------


@dataclass
class TableReport:
    source: str
    target: str
    rows: int = 0
    left_behind: list[str] = field(default_factory=list)  # source columns the hub lacks


@dataclass
class Report:
    tables: list[TableReport] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # "part: table" with no counterpart
    broken_links: list[str] = field(default_factory=list)
    nul_dropped: int = 0
    dry_run: bool = False
    rolled_back: bool = False

    def lines(self) -> list[str]:
        out = [f"{t.source} -> {t.target}: {t.rows} rows"
               + (f" (left behind: {', '.join(t.left_behind)})" if t.left_behind else "")
               for t in self.tables]
        out += [f"skipped, no table in the hub: {name}" for name in self.skipped]
        if self.nul_dropped:
            out.append(f"NUL characters dropped from {self.nul_dropped} values")
        out += [f"BROKEN LINK: {line}" for line in self.broken_links]
        if self.dry_run:
            out.append("Dry run: everything rolled back.")
        elif self.rolled_back:
            out.append("Rolled back because of the broken links above: nothing was kept.")
        else:
            out.append("Committed.")
        return out


async def _reflect(conn: AsyncConnection) -> dict[str, MetaData]:
    found = {}
    for schema in {schema for schema, _ in PARTS.values()}:
        metadata = MetaData()
        await conn.run_sync(lambda sync, m=metadata, s=schema: m.reflect(
            sync, schema=None if s == "public" else s))
        found[schema] = metadata
    return found


def _target(metadata: dict[str, MetaData], part: str, name: str) -> Table | None:
    schema, prefix = PARTS[part]
    if name == "alembic_version":
        return None
    if part == "posting" and name.startswith("curator_"):
        return None  # never a posting table; only the curator fills these
    key = f"{prefix}{name}" if schema == "public" else f"{schema}.{prefix}{name}"
    return metadata[schema].tables.get(key)


def _quoted(table: Table) -> str:
    return f'"{table.schema}"."{table.name}"' if table.schema else f'"{table.name}"'


async def _refuse_if_not_empty(conn: AsyncConnection, tables: list[Table]) -> None:
    full = []
    for table in tables:
        if table.name == "alembic_version" or table.fullname in SEEDED:
            continue
        if (await conn.execute(select(text("1")).select_from(table).limit(1))).first():
            full.append(table.fullname)
    if full:
        raise RuntimeError(
            "The hub's database already holds rows in " + ", ".join(sorted(full))
            + ". Import into a fresh database (alembic upgrade head, nothing else), before "
            "the hub's first start.")


async def _copy(conn: AsyncConnection, source: Source, name: str, table: Table,
                report: Report, counters: Counters) -> None:
    source_columns = source.columns(name)
    columns = [c for c in source_columns if c in table.c]
    entry = TableReport(name, table.fullname,
                        left_behind=[c for c in source_columns if c not in table.c])
    report.tables.append(entry)
    if not columns:
        return
    converts = []
    for column in columns:
        coltype = table.c[column].type
        if isinstance(coltype, JSON):
            # Reflected JSON writes Python None as JSON null; a SQL NULL must stay NULL.
            coltype.none_as_null = True
        converts.append(converter(coltype, counters))
    statement = table.insert()
    for batch in source.rows(name, columns):
        rows = []
        for raw in batch:
            row = {}
            for column, convert, value in zip(columns, converts, raw, strict=True):
                try:
                    row[column] = None if value is None else convert(value)
                except (TypeError, ValueError, UnicodeDecodeError) as exc:
                    raise Unconvertible(
                        f"{name}.{column}: {value!r:.80} cannot go into {table.fullname} "
                        f"({table.c[column].type}): {exc}") from exc
            rows.append(row)
        await conn.execute(statement, rows)
        entry.rows += len(rows)


async def _reset_sequences(conn: AsyncConnection, tables: list[Table]) -> None:
    """Each serial column's sequence moved past the highest id copied, so the hub's next row
    does not collide with an imported one."""
    for table in tables:
        for column in table.primary_key.columns:
            if not isinstance(column.type, Integer):
                continue
            sequence = (await conn.execute(text("SELECT pg_get_serial_sequence(:t, :c)"),
                                           {"t": _quoted(table), "c": column.name})).scalar()
            if sequence:
                highest = f'(SELECT max("{column.name}") FROM {_quoted(table)})'
                await conn.execute(
                    text(f"SELECT setval(:s, COALESCE({highest}, 1), {highest} IS NOT NULL)"),
                    {"s": sequence})


async def _check_links(conn: AsyncConnection, tables: list[Table]) -> list[str]:
    """Every single-column foreign key, checked by query: rows were loaded with the checks off."""
    broken = []
    for table in tables:
        for fk in table.foreign_key_constraints:
            if len(fk.columns) != 1:
                continue
            child = next(iter(fk.columns))
            parent = fk.elements[0].column
            count = (await conn.execute(text(
                f'SELECT count(*) FROM {_quoted(table)} c WHERE c."{child.name}" IS NOT NULL '
                f"AND NOT EXISTS (SELECT 1 FROM {_quoted(parent.table)} p "
                f'WHERE p."{parent.name}" = c."{child.name}")'))).scalar()
            if count:
                broken.append(f"{table.fullname}.{child.name}: {count} rows name a missing "
                              f"{parent.table.fullname}.{parent.name}")
    return broken


async def run(engine: AsyncEngine, sources: dict[str, Source], *,
              dry_run: bool = False, keep_broken_links: bool = False) -> Report:
    """Copy every source (``{"posting": ..., "curator": ..., "metrics": ...}``, any of them) into
    the hub's database, in one transaction. Raises, keeping nothing, if a value does not fit or
    the database already holds rows. A row naming a row that is not there rolls it all back too,
    unless ``keep_broken_links``: the old databases checked their links, so one is more likely
    the import's mistake than the data's."""
    report = Report(dry_run=dry_run)
    counters = Counters()
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            metadata = await _reflect(conn)
            plan: list[tuple[Source, str, Table]] = []
            for part, source in sources.items():
                for name in source.tables():
                    table = _target(metadata, part, name)
                    if table is None:
                        report.skipped.append(f"{part}: {name}")
                    else:
                        plan.append((source, name, table))
            every_table = [t for m in metadata.values() for t in m.sorted_tables]
            await _refuse_if_not_empty(conn, every_table)
            await conn.execute(text("SET LOCAL session_replication_role = replica"))
            for source, name, table in plan:
                if table.fullname in SEEDED:
                    await conn.execute(table.delete())
                log.info("Copying %s into %s", name, table.fullname)
                await _copy(conn, source, name, table, report, counters)
            await conn.execute(text("SET LOCAL session_replication_role = origin"))
            await _reset_sequences(conn, [table for *_, table in plan])
            report.broken_links = await _check_links(conn, every_table)
            report.nul_dropped = counters.nul_dropped
            if dry_run or (report.broken_links and not keep_broken_links):
                report.rolled_back = True
                await transaction.rollback()
            else:
                await transaction.commit()
        except BaseException:
            if transaction.is_active:
                await transaction.rollback()
            raise
    return report


# --- Files ---------------------------------------------------------------------------------

#: The curator's old data folder holds its database and the backups made beside it; those stay
#: behind (the database is imported, not copied).
CURATOR_LEFT_BEHIND = ("*.db", "*.db-wal", "*.db-shm", "*.bak-*")


def copy_files(source: Path, target: Path, *, ignore: tuple[str, ...] = (),
               dry_run: bool = False) -> int:
    """Copy a folder's files into another, keeping the layout. A file already there with the
    same size is left alone, so a second run after an interruption copies only what is missing.
    A name matching ``ignore`` (any part of its path) is skipped. Returns how many files were
    (or, in a dry run, would be) copied."""
    source, target = Path(source), Path(target)
    if not source.is_dir():
        raise FileNotFoundError(f"No folder at {source}")
    copied = 0
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if any(fnmatch(part, pattern) for part in relative.parts for pattern in ignore):
            continue
        if not path.is_file():
            continue
        destination = target / relative
        if destination.is_file() and destination.stat().st_size == path.stat().st_size:
            continue
        copied += 1
        if not dry_run:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
    return copied
