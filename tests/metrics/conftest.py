import os
import shutil
import socket
import subprocess
import tempfile
import time
from itertools import count

import pymysql
import pytest

from cypher_metrics import migrate
from cypher_metrics.config import Settings


@pytest.fixture(scope="session")
def mysql_server():
    """A throwaway MariaDB/MySQL server on a free loopback port, so the tests never touch a real database."""
    exe = shutil.which("mariadbd") or shutil.which("mysqld")
    if not exe:
        pytest.skip("no mariadbd/mysqld available")
    d = tempfile.mkdtemp()
    install = shutil.which("mariadb-install-db") or shutil.which("mysql_install_db")
    if install:
        subprocess.run([install, f"--datadir={d}/data", "--auth-root-authentication-method=normal"],
                       check=True, capture_output=True)
    else:
        subprocess.run([exe, "--initialize-insecure", f"--datadir={d}/data"], check=True, capture_output=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # MySQL refuses to start when its default secure-file-priv directory is
    # missing (Ubuntu packaging), and mariadbd does not know --mysqlx.
    extra = [] if shutil.which("mariadbd") else ["--secure-file-priv=", "--mysqlx=OFF"]
    log = open(f"{d}/server.log", "w")
    proc = subprocess.Popen([exe, f"--datadir={d}/data", f"--socket={d}/s.sock", f"--pid-file={d}/s.pid",
                             "--bind-address=127.0.0.1", f"--port={port}", "--user=root", *extra],
                            stdout=log, stderr=subprocess.STDOUT)
    c = None
    for _ in range(120):
        try:
            c = pymysql.connect(host="127.0.0.1", port=port, user="root", autocommit=True, charset="utf8mb4")
            break
        except pymysql.err.OperationalError:
            time.sleep(0.5)
    assert c, "server did not start:\n" + open(f"{d}/server.log").read()[-2000:]
    yield {"port": port, "admin": c}
    c.close()
    proc.terminate()
    proc.wait()
    shutil.rmtree(d, ignore_errors=True)


_names = count()


@pytest.fixture
def fresh_database(mysql_server):
    """An empty database, and the Settings that point at it."""
    name = f"m{next(_names)}"
    mysql_server["admin"].cursor().execute(f"CREATE DATABASE {name} CHARACTER SET utf8mb4")
    settings = Settings(_env_file=None, metrics_db_host="127.0.0.1", metrics_db_port=mysql_server["port"],
                        metrics_db_user="root", metrics_db_password="", metrics_db_name=name,
                        posting_api_token="test-token", posting_url="http://posting.test")
    return settings


@pytest.fixture
def migrated(fresh_database):
    from cypher_metrics.db import connect

    conn = connect(settings=fresh_database)
    migrate.migrate(conn)
    conn.close()
    return fresh_database
