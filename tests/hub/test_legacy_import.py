"""The cutover import (``hub/legacy_import.py``) into a fresh, migrated database.

The MySQL side is stood in for by rows shaped as pymysql returns them (ints for booleans, JSON
as text, naive datetimes); the curator's side is a real SQLite file, shaped as the curator
wrote it (dates as text, embeddings as float32 bytes).
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from array import array
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from hub import legacy_import

ROOT = Path(__file__).resolve().parents[2]
SERVER = os.environ.get("DATABASE_URL", "postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub")
SERVER = SERVER.rsplit("/", 1)[0] + "/"
NAME = "hub_import_test"


class Rows(legacy_import.Source):
    """A MySQL database, as pymysql would hand its rows over."""

    def __init__(self, tables: dict[str, tuple[list[str], list[tuple]]]):
        self.data = tables

    def tables(self):
        return sorted(self.data)

    def columns(self, table):
        return list(self.data[table][0])

    def rows(self, table, columns):
        names, rows = self.data[table]
        positions = [names.index(c) for c in columns]
        yield [tuple(row[i] for i in positions) for row in rows]


@pytest.fixture
async def engine():
    admin = create_async_engine(SERVER + "postgres", isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)"))
        await conn.execute(text(f"CREATE DATABASE {NAME}"))
    # Alembic in its own process: it reads the URL from settings, which this process may
    # already have pointed elsewhere.
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True,
                   capture_output=True, env={**os.environ, "DATABASE_URL": SERVER + NAME})
    target = create_async_engine(SERVER + NAME)
    yield target
    await target.dispose()
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)"))
    await admin.dispose()


WHEN = datetime(2026, 11, 1, 9, 30)


def posting(author_id: int = 5) -> Rows:
    return Rows({
        "alembic_version": (["version_num"], [("c6e2a8d40f17",)]),
        "weekly_digests": (["id"], [(1,)]),
        "authors": (["id", "name", "created_at", "updated_at"],
                    [(5, "Seneca", WHEN, WHEN)]),
        "quotes": (["id", "text", "char_count", "author_id", "times_posted", "created_at",
                    "status"],
                   [(9, "Luck is what happens when preparation meets opportunity.", 55,
                     author_id, 0, WHEN, "active")]),
        "scheduled_posts": (
            ["id", "source", "content_type", "platforms", "scheduled_time", "cooldown_days",
             "status", "created_at", "retry_count", "max_retries", "options", "retired_col"],
            [(40, "manual", "custom_text", '{"bluesky": {}}', WHEN, 180, "posted", WHEN, 0, 3,
              None, "gone"),
             (41, "manual", "custom_text", '{"mastodon": {}}', WHEN, 180, "pending", WHEN, 0, 3,
              '{"link": "https://example.org/a\\u0000b"}', "gone")]),
    })


def curator_file(tmp_path: Path) -> Path:
    path = tmp_path / "curator.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE sources (id INTEGER PRIMARY KEY, name TEXT, source_type TEXT,
            credibility REAL, is_active INTEGER, created_at TEXT);
        CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, url TEXT, url_hash TEXT,
            title_hash TEXT, source_id INTEGER, fetched_at TEXT, score_failures INTEGER,
            keep_from_prune INTEGER, title_embedding BLOB, duplicate_of_id INTEGER,
            factuality INTEGER);
        CREATE TABLE trend_subreddits (id INTEGER PRIMARY KEY, name TEXT);
    """)
    db.execute("INSERT INTO sources VALUES (3, 'Texas: Tribune', 'rss', 0.8, 1, "
               "'2026-11-01 10:00:00.123456')")
    vector = array("f", [0.6, 0.8]).tobytes()
    # 11 is a copy of 12, a row that comes after it: no table order would load this.
    db.execute("INSERT INTO articles VALUES (11, 'Copy', 'https://a.example/1', 'u1', 't1', 3, "
               "'2026-11-02 08:00:00', 0, 0, ?, 12, 4)", (vector,))
    db.execute("INSERT INTO articles VALUES (12, 'Lead', 'https://a.example/2', 'u2', 't2', 3, "
               "'2026-11-02 08:05:00', 0, 1, NULL, NULL, 4)")
    db.execute("INSERT INTO trend_subreddits VALUES (1, 'austin')")
    db.commit()
    db.close()
    return path


def metrics() -> Rows:
    return Rows({
        "era": (["id", "kind", "name", "start_date", "end_date", "note", "updated_at"],
                [(1, "show", "Praxis Run", date(2025, 1, 6), None, None, WHEN)]),
        # Seeded by the migration too: the old rows, hashtag since set, replace the seeded ones.
        "youtube_show": (["id", "name", "hashtag", "updated_at"],
                         [(1, "Cypher Report", "#cypherreport", WHEN)]),
    })


async def test_every_part_arrives_with_its_ids_types_and_links(engine, tmp_path):
    report = await legacy_import.run(engine, {
        "posting": posting(),
        "curator": legacy_import.SQLiteSource(curator_file(tmp_path), tmp_path / "scratch"),
        "metrics": metrics(),
    })

    assert not report.rolled_back and not report.broken_links
    assert {"posting: alembic_version", "posting: weekly_digests",
            "curator: trend_subreddits"} == set(report.skipped)
    rows = {t.target: t for t in report.tables}
    assert rows["scheduled_posts"].rows == 2 and rows["scheduled_posts"].left_behind == ["retired_col"]
    assert rows["curator_articles"].left_behind == ["factuality"]
    assert rows["metrics.era"].rows == 1
    assert report.nul_dropped == 1  # the \u0000 in post 41's link: PostgreSQL cannot hold one

    async with engine.connect() as conn:
        posts = (await conn.execute(text(
            "SELECT id, platforms, options IS NULL FROM scheduled_posts ORDER BY id"))).all()
        assert posts[0] == (40, {"bluesky": {}}, True)  # a SQL NULL stayed NULL
        assert posts[1][1] == {"mastodon": {}}
        link = (await conn.execute(text("SELECT options->>'link' FROM scheduled_posts WHERE id = 41"))).scalar()
        assert link == "https://example.org/ab"
        assert (await conn.execute(text("SELECT name FROM authors WHERE id = 5"))).scalar() == "Seneca"
        article = (await conn.execute(text(
            "SELECT keep_from_prune, duplicate_of_id, fetched_at, title_embedding::text "
            "FROM curator_articles WHERE id = 11"))).one()
        assert article[:3] == (False, 12, datetime(2026, 11, 2, 8, 0))
        assert article[3] == "[0.6,0.8]"
        source = (await conn.execute(text(
            "SELECT is_active, created_at FROM curator_sources WHERE id = 3"))).one()
        assert source == (True, datetime(2026, 11, 1, 10, 0, 0, 123456))
        assert (await conn.execute(text("SELECT start_date FROM metrics.era"))).scalar() == date(2025, 1, 6)
        shows = (await conn.execute(text("SELECT id, hashtag FROM metrics.youtube_show"))).all()
        assert shows == [(1, "#cypherreport")]
        # A table the old database lacks keeps what the migration seeded.
        assert (await conn.execute(text("SELECT count(*) FROM metrics.source"))).scalar() == 10

        # Each sequence is past the highest id copied: the hub's next row does not collide.
        new = (await conn.execute(text(
            "INSERT INTO authors (name) VALUES ('Marcus') RETURNING id"))).scalar()
        assert new == 6


async def test_a_database_with_rows_is_refused(engine, tmp_path):
    await legacy_import.run(engine, {"metrics": metrics()})
    with pytest.raises(RuntimeError, match=r"already holds rows in metrics\.era"):
        await legacy_import.run(engine, {"metrics": metrics()})


async def test_a_dry_run_keeps_nothing(engine):
    report = await legacy_import.run(engine, {"posting": posting()}, dry_run=True)
    assert report.tables and report.dry_run
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM quotes"))).scalar() == 0


async def test_a_broken_link_rolls_it_all_back(engine):
    report = await legacy_import.run(engine, {"posting": posting(author_id=99)})
    assert report.rolled_back
    assert any("quotes.author_id: 1 rows" in line for line in report.broken_links)
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM authors"))).scalar() == 0


async def test_a_value_that_does_not_fit_stops_the_import(engine):
    bad = posting()
    names, rows = bad.data["scheduled_posts"]
    bad.data["scheduled_posts"] = (names, [(*rows[0][:3], "{not json", *rows[0][4:])])
    with pytest.raises(legacy_import.Unconvertible, match=r"scheduled_posts\.platforms"):
        await legacy_import.run(engine, {"posting": bad})
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM authors"))).scalar() == 0


def test_a_wal_database_in_a_read_only_folder_is_read_from_a_copy(tmp_path):
    folder = tmp_path / "old"
    folder.mkdir()
    db = sqlite3.connect(folder / "curator.db")
    db.execute("PRAGMA journal_mode=wal")
    db.execute("CREATE TABLE sources (id INTEGER PRIMARY KEY, name TEXT)")
    db.execute("INSERT INTO sources VALUES (1, 'in the WAL file')")
    db.commit()
    # Left open, so the newest commit is still only in curator.db-wal, as after a crash.
    folder.chmod(0o555)
    try:
        source = legacy_import.SQLiteSource(folder / "curator.db", tmp_path / "scratch")
        assert list(source.rows("sources", ["name"])) == [[("in the WAL file",)]]
        source.close()
        assert not (tmp_path / "scratch").exists()
    finally:
        folder.chmod(0o755)
        db.close()


def test_files_are_copied_once_and_the_curators_database_stays_behind(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "media").mkdir(parents=True)
    (old / "ratings").mkdir()
    (old / "media" / "a.jpg").write_bytes(b"jpeg")
    (old / "ratings" / "mbfc.json").write_text("[]")
    for name in ("curator.db", "curator.db-wal", "curator.db.bak-20261101T0000"):
        (old / name).write_bytes(b"x")

    ignore = legacy_import.CURATOR_LEFT_BEHIND
    assert legacy_import.copy_files(old, new, ignore=ignore, dry_run=True) == 2
    assert not new.exists()
    assert legacy_import.copy_files(old, new, ignore=ignore) == 2
    assert sorted(p.relative_to(new).as_posix() for p in new.rglob("*") if p.is_file()) == [
        "media/a.jpg", "ratings/mbfc.json"]
    assert legacy_import.copy_files(old, new, ignore=ignore) == 0  # already there


# --- Against a real MySQL, when one is named ------------------------------------------------

MYSQL = os.environ.get("LEGACY_MYSQL_TEST_URL", "")  # mysql://user@host:port/db; password apart


@pytest.mark.skipif(not MYSQL, reason="set LEGACY_MYSQL_TEST_URL (and LEGACY_MYSQL_PASSWORD)")
async def test_a_real_mysql_is_read_as_pymysql_returns_it(engine):
    """The MySQL types the posting app used -- TINYINT(1), JSON, ENUM, DATETIME(6), LONGTEXT
    -- through pymysql's own shapes, not the stand-in above. The database is emptied first."""
    password = os.environ.get("LEGACY_MYSQL_PASSWORD", "")
    from urllib.parse import urlsplit

    import pymysql
    parts = urlsplit(MYSQL)
    db = pymysql.connect(host=parts.hostname, port=parts.port or 3306, user=parts.username,
                         password=password, database=parts.path.strip("/"), charset="utf8mb4")
    with db.cursor() as cursor:
        for table in ("quotes", "authors", "scheduled_posts"):
            cursor.execute(f"DROP TABLE IF EXISTS {table}")
        cursor.execute("CREATE TABLE authors (id INT PRIMARY KEY, name VARCHAR(255), "
                       "created_at DATETIME, updated_at DATETIME)")
        cursor.execute("CREATE TABLE quotes (id INT PRIMARY KEY, text LONGTEXT, char_count INT, "
                       "author_id INT, times_posted INT, created_at DATETIME(6), "
                       "status ENUM('active','archived'), FOREIGN KEY (author_id) REFERENCES authors(id))")
        cursor.execute("CREATE TABLE scheduled_posts (id INT PRIMARY KEY, source VARCHAR(20), "
                       "content_type VARCHAR(20), platforms JSON, scheduled_time DATETIME, "
                       "cooldown_days INT, status VARCHAR(20), created_at DATETIME, "
                       "retry_count INT, max_retries INT, options JSON, is_recurring TINYINT(1))")
        cursor.execute("INSERT INTO authors VALUES (5, 'Épictète', '2026-11-01 09:30:00', "
                       "'2026-11-01 09:30:00')")
        cursor.execute("INSERT INTO quotes VALUES (9, 'Il est un seul chemin — « le bonheur ».', "
                       "40, 5, 2, '2026-11-01 09:30:00.250000', 'active')")
        cursor.execute("""INSERT INTO scheduled_posts VALUES (40, 'manual', 'custom_text',
                       '{"bluesky": {"x": true}}', '2026-11-01 09:30:00', 180, 'posted',
                       '2026-11-01 09:30:00', 0, 3, NULL, 1)""")
    db.commit()
    db.close()

    source = legacy_import.MySQLSource(MYSQL, password)
    try:
        report = await legacy_import.run(engine, {"posting": source})
    finally:
        source.close()

    assert not report.rolled_back
    assert {t.target: t.rows for t in report.tables} == {
        "authors": 1, "quotes": 1, "scheduled_posts": 1}
    async with engine.connect() as conn:
        quote = (await conn.execute(text(
            "SELECT q.text, q.created_at, q.status, a.name FROM quotes q JOIN authors a "
            "ON a.id = q.author_id"))).one()
        assert quote == ("Il est un seul chemin — « le bonheur ».",
                         datetime(2026, 11, 1, 9, 30, 0, 250000), "active", "Épictète")
        post = (await conn.execute(text(
            "SELECT platforms, options IS NULL FROM scheduled_posts"))).one()
        assert post == ({"bluesky": {"x": True}}, True)
