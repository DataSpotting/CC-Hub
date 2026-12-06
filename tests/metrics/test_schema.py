"""The metrics tables' own rules: what they refuse, so the pullers can rely on it."""
import asyncio

import asyncpg
import pytest
from sqlalchemy import text

from hub.metrics import schema
from hub.metrics.config import Settings
from hub.metrics.db import make_engine
from tests.metrics.syncdb import SyncDB


async def _create(settings):
    engine = make_engine(settings)
    async with engine.begin() as conn:
        await schema.create(conn, settings.metrics_db_schema)
    await engine.dispose()


@pytest.fixture(scope="module")
def conn(pg_database):
    settings = Settings(_env_file=None, database_url=pg_database, metrics_db_schema="schema_rules")
    asyncio.run(_create(settings))
    c = SyncDB(settings)
    yield c
    c.close()


def test_the_seeded_sources_and_shows_are_there(conn):
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM source")
    assert cur.fetchone()[0] == 10  # the platforms, plus the posting app and the curator
    cur.execute("SELECT name FROM youtube_show ORDER BY id")
    assert [r[0] for r in cur.fetchall()] == ["Cypher Report", "Cypher State", "Cypher Clash", "Praxis Run"]
    cur.execute("INSERT INTO source (name, kind) VALUES ('substack2', 'newsletter')")
    assert cur.lastrowid == 11, "the identity carries on after the seeded ids"


def test_every_sql_file_is_one_an_alembic_revision_runs():
    from pathlib import Path

    revisions = (Path(schema.SQL_DIR).parent / "versions").glob("*.py")
    named = "".join(p.read_text() for p in revisions)
    assert schema.sql_files(), "no metrics SQL found"
    for path in schema.sql_files():
        assert path.name in named, f"{path.name} is not run by any revision"


async def test_a_missing_schema_stops_start_up(fresh_database):
    engine = make_engine(fresh_database)
    with pytest.raises(schema.SchemaMissing, match="alembic upgrade head"):
        await schema.check(engine, fresh_database.metrics_db_schema)
    async with engine.begin() as c:
        await schema.create(c, fresh_database.metrics_db_schema)
        assert (await c.execute(text("SELECT COUNT(*) FROM source"))).scalar() == 10
    await schema.check(engine, fresh_database.metrics_db_schema)
    await engine.dispose()


def test_a_schema_name_must_be_plain():
    with pytest.raises(ValueError):
        Settings(_env_file=None, metrics_db_schema="metrics; drop table x")


def _item(cur):
    cur.execute("SELECT id FROM source WHERE name='youtube'")
    sid = cur.fetchone()[0]
    cur.execute("INSERT INTO account (source_id, external_id) VALUES (%s,'UC1')", (sid,))
    aid = cur.lastrowid
    cur.execute("INSERT INTO content_item (account_id, kind, external_id) VALUES (%s,'short','v1')", (aid,))
    return cur.lastrowid


def _snap(cur, item, **cols):
    cols = {"basis": "cumulative", "taken_at": "2026-10-01 00:00:00", **cols}
    names = ", ".join(["content_item_id", *cols])
    cur.execute(f"INSERT INTO item_snapshot ({names}) VALUES (%s{', %s' * len(cols)})", (item, *cols.values()))
    return cur.lastrowid


def test_daily_reading_is_unique_per_item_and_day(conn):
    cur = conn.cursor()
    item = _item(cur)
    _snap(cur, item, basis="daily", reading_date="2026-10-01", views=5)
    with pytest.raises(asyncpg.UniqueViolationError):
        _snap(cur, item, basis="daily", reading_date="2026-10-01", views=6)
    # point-in-time readings (no date) may repeat when they carry no source_ref
    for _ in range(2):
        _snap(cur, item, views=1)


def test_source_ref_makes_a_repeated_pull_a_no_op(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    _snap(cur, item, source_ref="posting:engagement:1", checkpoint=7, reposts=1, quotes=2, saves=3)
    with pytest.raises(asyncpg.UniqueViolationError):
        _snap(cur, item, source_ref="posting:engagement:1", checkpoint=7)


def test_basis_has_no_default(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    with pytest.raises(asyncpg.NotNullViolationError):
        cur.execute("INSERT INTO item_snapshot (content_item_id, taken_at) VALUES (%s, NOW())", (item,))


def test_platform_ids_are_case_sensitive(conn):
    cur = conn.cursor()
    cur.execute("SELECT account_id FROM content_item LIMIT 1")
    acct = cur.fetchone()[0]
    for ext in ("aBc", "abc"):
        cur.execute("INSERT INTO content_item (account_id, kind, external_id) VALUES (%s,'video',%s)", (acct, ext))
    with pytest.raises(asyncpg.UniqueViolationError):
        cur.execute("INSERT INTO content_item (account_id, kind, external_id) VALUES (%s,'video','abc')", (acct,))


def test_one_follower_reading_per_account_per_day(conn):
    cur = conn.cursor()
    cur.execute("SELECT account_id FROM content_item LIMIT 1")
    acct = cur.fetchone()[0]
    ins = "INSERT INTO account_snapshot (account_id, taken_at, reading_date, followers) VALUES (%s, NOW(), '2026-10-01', %s)"
    cur.execute(ins, (acct, 10))
    with pytest.raises(asyncpg.UniqueViolationError):
        cur.execute(ins, (acct, 11))


def test_an_upsert_keeps_a_reading_s_children(conn):
    """Why re-reads are INSERT ... ON CONFLICT DO UPDATE: the row keeps its id, so its children stay."""
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    snap = _snap(cur, item, basis="daily", reading_date="2026-10-05", views=1)
    cur.execute("INSERT INTO traffic_snapshot (item_snapshot_id, source_type, views) VALUES (%s,'SEARCH',1)", (snap,))
    cur.execute("INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, basis, views) "
                "VALUES (%s, NOW(), '2026-10-05', 'daily', 2) "
                "ON CONFLICT (content_item_id, reading_date) DO UPDATE SET views = EXCLUDED.views", (item,))
    cur.execute("SELECT id, views FROM item_snapshot WHERE content_item_id=%s AND reading_date='2026-10-05'", (item,))
    assert cur.fetchone() == (snap, 2)
    cur.execute("SELECT COUNT(*) FROM traffic_snapshot WHERE item_snapshot_id=%s", (snap,))
    assert cur.fetchone()[0] == 1


def test_names_from_youtube_compare_without_regard_to_case(conn):
    """MySQL's collation made "Union Strike" and "union strike" one search term; citext keeps that."""
    cur = conn.cursor()
    cur.execute("SELECT id FROM item_snapshot LIMIT 1")
    snap = cur.fetchone()[0]
    cur.execute("INSERT INTO search_term_snapshot (item_snapshot_id, term, views) VALUES (%s, 'Union Strike', 1)", (snap,))
    with pytest.raises(asyncpg.UniqueViolationError):
        cur.execute("INSERT INTO search_term_snapshot (item_snapshot_id, term, views) VALUES (%s, 'union strike', 1)",
                    (snap,))
    with pytest.raises(asyncpg.UniqueViolationError):
        cur.execute("INSERT INTO youtube_show (name, updated_at) VALUES ('praxis run', NOW())")


def test_a_count_cannot_be_negative(conn):
    """The UNSIGNED columns refused a negative in MySQL; a CHECK does it here."""
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    with pytest.raises(asyncpg.CheckViolationError):
        _snap(cur, item, reach=-1)


def test_whole_seconds_are_kept_as_mysql_kept_them(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    snap = _snap(cur, item, taken_at="2026-10-01 10:00:00.6")
    cur.execute("SELECT taken_at FROM item_snapshot WHERE id=%s", (snap,))
    assert str(cur.fetchone()[0]) == "2026-10-01 10:00:01"


def test_text_version_written_once_per_hash(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    ins = ("INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) "
           "VALUES (%s,'description','hello',repeat('a',64),NOW())")
    cur.execute(ins, (item,))
    with pytest.raises(asyncpg.UniqueViolationError):
        cur.execute(ins, (item,))
