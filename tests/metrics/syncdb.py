"""A small synchronous connection for the tests' seed scripts, in place of pymysql.

The seeds (``dashboard_seed``) and the schema tests were written against pymysql's
cursor: ``execute(sql, args)`` with ``%s``, ``fetchone``, ``lastrowid``. This keeps
that shape over asyncpg, run on a loop in a thread of its own so it also works
from inside an async test. Like pymysql, it puts the values into the SQL itself,
quoted, so the server reads ``'2026-10-01'`` by its column's type as MySQL did;
asyncpg's own parameters would insist on a Python ``date``. Tests only: the app
binds its parameters.
"""
from __future__ import annotations

import asyncio
import re
import threading
from datetime import date, datetime
from decimal import Decimal

import asyncpg
from sqlalchemy.engine import make_url

from hub.metrics.db import server_settings


def literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"  # the flag columns are smallint 0/1, as in MySQL
    if isinstance(value, int | float | Decimal):
        return repr(value) if isinstance(value, float) else str(value)
    if isinstance(value, datetime | date):
        return f"'{value.isoformat(sep=' ') if isinstance(value, datetime) else value.isoformat()}'"
    return "'" + str(value).replace("'", "''") + "'"


def interpolate(sql: str, args) -> str:
    values = iter(args)
    return re.sub(r"%s", lambda _: literal(next(values)), sql)


class SyncDB:
    def __init__(self, settings):
        url = make_url(settings.database_url)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._conn = self._run(asyncpg.connect(
            host=url.host, port=url.port, user=url.username, password=url.password, database=url.database,
            server_settings=server_settings(settings)))
        self._rows: list[tuple] = []
        self.lastrowid = None

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def cursor(self):
        return self

    def execute(self, sql: str, args=()) -> None:
        sql = interpolate(sql, args)
        if re.match(r"\s*INSERT\b", sql, re.I) and not re.search(r"\bRETURNING\b", sql, re.I):
            sql += " RETURNING *"
        records = self._run(self._conn.fetch(sql))
        self._rows = [tuple(r.values()) for r in records]
        self.lastrowid = records[0].get("id") if records and "id" in records[0].keys() else None

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def close(self) -> None:
        self._run(self._conn.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
