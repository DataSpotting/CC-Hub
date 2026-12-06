"""Upgrading a database made by an older version: the retired column and table, and the backup."""

from __future__ import annotations

import sqlite3

import pytest

from hub.curator import database

OLD_SCORES = """
CREATE TABLE article_scores (
    id INTEGER NOT NULL PRIMARY KEY,
    article_id INTEGER NOT NULL,
    relevance INTEGER NOT NULL,
    factuality INTEGER NOT NULL,
    trend_boost FLOAT NOT NULL,
    combined_score FLOAT NOT NULL,
    reasoning TEXT,
    trending_match VARCHAR(500),
    model_version VARCHAR(100),
    scored_at DATETIME NOT NULL,
    UNIQUE (article_id)
)
"""


def make_old_database(path, rows=3):
    conn = sqlite3.connect(path)
    conn.execute(OLD_SCORES)
    conn.execute("CREATE INDEX ix_article_scores_combined ON article_scores (combined_score)")
    for i in range(1, rows + 1):
        conn.execute(
            "INSERT INTO article_scores (article_id, relevance, factuality, trend_boost,"
            " combined_score, reasoning, model_version, scored_at)"
            " VALUES (?, ?, ?, 0.5, ?, ?, 'llama3.2', '2026-09-29 15:00:00')",
            (i, 3 + i % 3, 5 - i, 40.0 + i, f"why {i}"),
        )
    conn.commit()
    conn.close()


def columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def backups(path):
    return sorted(p for p in path.parent.iterdir() if p.name.startswith(f"{path.name}.bak-"))


async def upgrade(path):
    database.configure(f"sqlite+aiosqlite:///{path.as_posix()}")
    try:
        return await database.init_db()
    finally:
        await database.dispose()


async def test_the_retired_column_is_dropped_and_every_score_survives(tmp_path):
    path = tmp_path / "curator.db"
    make_old_database(path)

    changed = await upgrade(path)

    cols = columns(path, "article_scores")
    assert "factuality" not in cols
    assert {"relevance", "combined_score", "reasoning", "source_reliability"} <= set(cols)
    assert any("dropped article_scores.factuality" in line for line in changed)
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT article_id, relevance, combined_score, reasoning, model_version"
        " FROM article_scores ORDER BY article_id"
    ).fetchall()
    assert rows == [(1, 4, 41.0, "why 1", "llama3.2"), (2, 5, 42.0, "why 2", "llama3.2"),
                    (3, 3, 43.0, "why 3", "llama3.2")]
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(article_scores)")}
    conn.close()
    assert "ix_article_scores_combined" in indexes


async def test_the_unique_article_id_still_holds(tmp_path):
    path = tmp_path / "curator.db"
    make_old_database(path, rows=1)
    await upgrade(path)
    conn = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO article_scores (article_id, relevance, trend_boost, combined_score,"
            " scored_at) VALUES (1, 3, 0, 10, '2026-09-29 15:00:00')"
        )
    conn.close()


async def test_a_backup_with_the_old_column_is_left_beside_the_database(tmp_path):
    path = tmp_path / "curator.db"
    make_old_database(path)
    await upgrade(path)
    (backup,) = backups(path)
    assert "factuality" in columns(backup, "article_scores")
    conn = sqlite3.connect(backup)
    assert conn.execute("SELECT count(*) FROM article_scores").fetchone() == (3,)
    conn.close()


async def test_a_second_start_changes_nothing_and_makes_no_new_backup(tmp_path):
    path = tmp_path / "curator.db"
    make_old_database(path)
    await upgrade(path)
    again = await upgrade(path)
    assert not any("dropped" in line for line in again)
    assert len(backups(path)) == 1


async def test_a_new_database_has_no_such_column_and_no_backup(tmp_path):
    path = tmp_path / "curator.db"
    await upgrade(path)
    assert "factuality" not in columns(path, "article_scores")
    assert backups(path) == []


async def test_only_the_named_column_is_ever_dropped(tmp_path):
    path = tmp_path / "curator.db"
    make_old_database(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE article_scores ADD COLUMN mystery TEXT")
    conn.commit()
    conn.close()
    await upgrade(path)
    assert "mystery" in columns(path, "article_scores")


def test_a_memory_or_non_sqlite_url_is_left_alone():
    assert database._sqlite_file("sqlite+aiosqlite:///:memory:") is None
    assert database._sqlite_file("sqlite+aiosqlite://") is None
    assert database._sqlite_file("postgresql://u:p@h/db") is None


def test_an_old_sqlite_is_refused_with_a_clear_message(tmp_path, monkeypatch):
    path = tmp_path / "curator.db"
    make_old_database(path)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 34, 0))
    with pytest.raises(RuntimeError, match=r"needs 3\.35 or newer"):
        database.drop_retired(path)
    assert backups(path) == []
    assert "factuality" in columns(path, "article_scores")


def add_retired_table(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE trend_subreddits (id INTEGER PRIMARY KEY, name VARCHAR(21) NOT NULL UNIQUE,"
        " category VARCHAR(20) NOT NULL, is_active BOOLEAN NOT NULL, created_at DATETIME)"
    )
    conn.execute("INSERT INTO trend_subreddits (name, category, is_active) VALUES ('news', 'news', 1)")
    conn.commit()
    conn.close()


def tables(path):
    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


async def test_the_retired_table_is_dropped_after_a_backup_that_keeps_it(tmp_path):
    path = tmp_path / "curator.db"
    await upgrade(path)  # a current database...
    add_retired_table(path)  # ...that an older version left a table in

    changed = await upgrade(path)

    assert "trend_subreddits" not in tables(path)
    assert any("dropped table trend_subreddits" in line for line in changed)
    (backup,) = backups(path)
    conn = sqlite3.connect(backup)
    assert conn.execute("SELECT name FROM trend_subreddits").fetchall() == [("news",)]
    conn.close()
    assert not any("dropped" in line for line in await upgrade(path))
    assert len(backups(path)) == 1


async def test_only_the_named_table_is_ever_dropped(tmp_path):
    path = tmp_path / "curator.db"
    await upgrade(path)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE mystery (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    assert not any("dropped" in line for line in await upgrade(path))
    assert "mystery" in tables(path)
    assert backups(path) == []


def test_dropping_a_table_alone_does_not_need_a_newer_sqlite(tmp_path, monkeypatch):
    path = tmp_path / "curator.db"
    add_retired_table(path)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 34, 0))
    (done,) = database.drop_retired(path)
    assert done.startswith("dropped table trend_subreddits")
    assert "trend_subreddits" not in tables(path)
