"""One PostgreSQL database for the run; each test gets a schema of its own.

The metrics tables are found through the connection's ``search_path``
(``hub.metrics.db``), so a test's schema is a whole, empty metrics database as far
as the code can tell, and nothing needs cleaning between tests. The server is the
one ``DATABASE_URL`` names (default the scratch server on 127.0.0.1:5433, user
hub), as for the posting and curator suites; the role must be allowed to create
databases.
"""
import asyncio
import os
from itertools import count

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from hub.metrics import schema
from hub.metrics.config import Settings
from hub.metrics.db import make_engine

SERVER_URL = os.environ.get("DATABASE_URL", "postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub")
TEST_DB_NAME = os.environ.get("METRICS_TEST_DB_NAME", "hub_metrics_test")
TEST_DATABASE_URL = make_url(SERVER_URL).set(database=TEST_DB_NAME).render_as_string(hide_password=False)


async def _admin():
    url = make_url(SERVER_URL)
    return await asyncpg.connect(host=url.host, port=url.port, user=url.username, password=url.password,
                                 database="postgres")


async def _create_database():
    admin = await _admin()
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
        await admin.execute(f"CREATE DATABASE {TEST_DB_NAME}")
    finally:
        await admin.close()
    url = make_url(TEST_DATABASE_URL)
    conn = await asyncpg.connect(host=url.host, port=url.port, user=url.username, password=url.password,
                                 database=TEST_DB_NAME)
    await conn.execute("CREATE EXTENSION IF NOT EXISTS citext")
    await conn.close()


async def _drop_database():
    admin = await _admin()
    try:
        await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
    finally:
        await admin.close()


@pytest.fixture(scope="session")
def pg_database():
    # Sync, with its own asyncio.run: each test has its own event loop, and an
    # async session fixture would need one loop for the whole run.
    asyncio.run(_create_database())
    yield TEST_DATABASE_URL
    asyncio.run(_drop_database())


_names = count()


@pytest.fixture
def fresh_database(pg_database):
    """Settings that point at a schema of this test's own, not made yet."""
    return Settings(_env_file=None, database_url=pg_database, metrics_db_schema=f"m{next(_names)}",
                    posting_api_token="test-token", posting_url="http://posting.test")


@pytest.fixture
async def migrated(fresh_database):
    """The metrics tables, made from the same SQL files the Alembic revisions run."""
    engine = make_engine(fresh_database)
    async with engine.begin() as conn:
        await schema.create(conn, fresh_database.metrics_db_schema)
    await engine.dispose()
    return fresh_database
