import os
import shutil
import subprocess
import tempfile
import time

import pymysql
import pytest

from cypher_metrics import migrate


@pytest.fixture(scope="module")
def conn():
    """Throwaway MariaDB/MySQL server, so the tests never touch a real database."""
    exe = shutil.which("mariadbd") or shutil.which("mysqld")
    if not exe:
        pytest.skip("no mariadbd/mysqld available")
    d = tempfile.mkdtemp()
    sock = os.path.join(d, "s.sock")
    install = shutil.which("mariadb-install-db") or shutil.which("mysql_install_db")
    if install:
        subprocess.run([install, f"--datadir={d}/data", "--auth-root-authentication-method=normal"],
                       check=True, capture_output=True)
    else:
        subprocess.run([exe, "--initialize-insecure", f"--datadir={d}/data"], check=True, capture_output=True)
    # MySQL refuses to start when its default secure-file-priv directory is
    # missing (Ubuntu packaging), and mariadbd does not know --mysqlx.
    extra = ["--secure-file-priv=", "--mysqlx=OFF"] if "mysqld" in os.path.basename(exe) and not shutil.which("mariadbd") else []
    log = open(f"{d}/server.log", "w")
    proc = subprocess.Popen([exe, f"--datadir={d}/data", f"--socket={sock}", f"--pid-file={d}/s.pid", "--skip-networking",
                             "--user=root", *extra], stdout=log, stderr=subprocess.STDOUT)
    c = None
    for _ in range(120):
        try:
            c = pymysql.connect(unix_socket=sock, user="root", autocommit=True, charset="utf8mb4")
            break
        except pymysql.err.OperationalError:
            time.sleep(0.5)
    assert c, "server did not start:\n" + open(f"{d}/server.log").read()[-2000:]
    c.cursor().execute("CREATE DATABASE m CHARACTER SET utf8mb4")
    c.select_db("m")
    yield c
    c.close()
    proc.terminate()
    proc.wait()
    shutil.rmtree(d, ignore_errors=True)


def test_migrate_applies_then_is_idempotent(conn):
    first = migrate.migrate(conn)
    assert first == ["0001_core", "0002_seed_sources", "0003_posting_backfill_fixes"]
    assert migrate.migrate(conn) == []
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM source")
    assert cur.fetchone()[0] == 8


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
