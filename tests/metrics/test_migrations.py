import pymysql
import pytest

from cypher_metrics import migrate


@pytest.fixture(scope="module")
def conn(mysql_server):
    from cypher_metrics.db import connect
    from cypher_metrics.config import Settings

    mysql_server["admin"].cursor().execute("CREATE DATABASE mig CHARACTER SET utf8mb4")
    c = connect(settings=Settings(_env_file=None, metrics_db_port=mysql_server["port"], metrics_db_user="root",
                                  metrics_db_password="", metrics_db_name="mig"))
    yield c
    c.close()


def test_migrate_applies_then_is_idempotent(conn):
    first = migrate.migrate(conn)
    assert first == ["0001_core", "0002_seed_sources", "0003_posting_backfill_fixes", "0004_posting_source_and_cursors", "0005_youtube_retention", "0006_signed_counts", "0007_wider_view_percentage", "0008_admin", "0009_eras", "0010_posting_detail", "0011_links_cards_thread_head", "0012_posting_video_links", "0013_youtube_reach", "0014_youtube_shows", "0015_curator_posts", "0016_comments", "0017_ab_tests"]
    assert migrate.migrate(conn) == []
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM source")
    assert cur.fetchone()[0] == 10  # the platforms, plus the posting app and the curator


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
    with pytest.raises(pymysql.err.IntegrityError):
        _snap(cur, item, basis="daily", reading_date="2026-10-01", views=6)
    # point-in-time readings (no date) may repeat when they carry no source_ref
    for _ in range(2):
        _snap(cur, item, views=1)


def test_source_ref_makes_a_repeated_pull_a_no_op(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    _snap(cur, item, source_ref="posting:engagement:1", checkpoint=7, reposts=1, quotes=2, saves=3)
    with pytest.raises(pymysql.err.IntegrityError):
        _snap(cur, item, source_ref="posting:engagement:1", checkpoint=7)


def test_basis_has_no_default(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    with pytest.raises(pymysql.err.OperationalError):
        cur.execute("INSERT INTO item_snapshot (content_item_id, taken_at) VALUES (%s, NOW())", (item,))


def test_platform_ids_are_case_sensitive(conn):
    cur = conn.cursor()
    cur.execute("SELECT account_id FROM content_item LIMIT 1")
    acct = cur.fetchone()[0]
    for ext in ("aBc", "abc"):
        cur.execute("INSERT INTO content_item (account_id, kind, external_id) VALUES (%s,'video',%s)", (acct, ext))
    with pytest.raises(pymysql.err.IntegrityError):
        cur.execute("INSERT INTO content_item (account_id, kind, external_id) VALUES (%s,'video','abc')", (acct,))


def test_one_follower_reading_per_account_per_day(conn):
    cur = conn.cursor()
    cur.execute("SELECT account_id FROM content_item LIMIT 1")
    acct = cur.fetchone()[0]
    ins = "INSERT INTO account_snapshot (account_id, taken_at, reading_date, followers) VALUES (%s, NOW(), '2026-10-01', %s)"
    cur.execute(ins, (acct, 10))
    with pytest.raises(pymysql.err.IntegrityError):
        cur.execute(ins, (acct, 11))


def test_replace_would_drop_children_so_upsert_keeps_them(conn):
    """Documents why re-reads must be INSERT ... ON DUPLICATE KEY UPDATE."""
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    snap = _snap(cur, item, basis="daily", reading_date="2026-10-05", views=1)
    cur.execute("INSERT INTO traffic_snapshot (item_snapshot_id, source_type, views) VALUES (%s,'SEARCH',1)", (snap,))
    cur.execute("INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, basis, views) "
                "VALUES (%s, NOW(), '2026-10-05', 'daily', 2) ON DUPLICATE KEY UPDATE views = VALUES(views)", (item,))
    cur.execute("SELECT COUNT(*) FROM traffic_snapshot WHERE item_snapshot_id=%s", (snap,))
    assert cur.fetchone()[0] == 1
    cur.execute("REPLACE INTO item_snapshot (content_item_id, taken_at, reading_date, basis, views) "
                "VALUES (%s, NOW(), '2026-10-05', 'daily', 3)", (item,))
    cur.execute("SELECT COUNT(*) FROM traffic_snapshot")
    assert cur.fetchone()[0] == 0


def test_text_version_written_once_per_hash(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    ins = ("INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) "
           "VALUES (%s,'description','hello',REPEAT('a',64),NOW())")
    cur.execute(ins, (item,))
    with pytest.raises(pymysql.err.IntegrityError):
        cur.execute(ins, (item,))
