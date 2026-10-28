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
    proc = subprocess.Popen([exe, f"--datadir={d}/data", f"--socket={sock}", f"--pid-file={d}/s.pid", "--skip-networking",
                             "--user=root"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    c = None
    for _ in range(60):
        try:
            c = pymysql.connect(unix_socket=sock, user="root", autocommit=True, charset="utf8mb4")
            break
        except pymysql.err.OperationalError:
            time.sleep(0.5)
    assert c, "server did not start"
    c.cursor().execute("CREATE DATABASE m CHARACTER SET utf8mb4")
    c.select_db("m")
    yield c
    c.close()
    proc.terminate()
    proc.wait()
    shutil.rmtree(d, ignore_errors=True)


def test_migrate_applies_then_is_idempotent(conn):
    first = migrate.migrate(conn)
    assert first == ["0001_core", "0002_seed_sources"]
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


def test_daily_reading_is_unique_per_item_and_day(conn):
    cur = conn.cursor()
    item = _item(cur)
    ins = ("INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, views) "
           "VALUES (%s, NOW(), '2026-10-01', %s)")
    cur.execute(ins, (item, 5))
    with pytest.raises(pymysql.err.IntegrityError):
        cur.execute(ins, (item, 6))
    # point-in-time readings (no date) may repeat
    for _ in range(2):
        cur.execute("INSERT INTO item_snapshot (content_item_id, taken_at, views) VALUES (%s, NOW(), 1)", (item,))


def test_text_version_written_once_per_hash(conn):
    cur = conn.cursor()
    cur.execute("SELECT id FROM content_item LIMIT 1")
    item = cur.fetchone()[0]
    ins = ("INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) "
           "VALUES (%s,'description','hello',REPEAT('a',64),NOW())")
    cur.execute(ins, (item,))
    with pytest.raises(pymysql.err.IntegrityError):
        cur.execute(ins, (item,))
