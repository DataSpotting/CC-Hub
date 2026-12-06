"""Test fixtures.

Tests run against a real PostgreSQL database, not SQLite: the scheduler's
claim relies on UPDATE row locking, the lock on advisory locks, and the schema
on JSONB, CITEXT and unaccent. None of that is exercised faithfully by SQLite.

The test database is separate from the development one, so a run never touches
real data.

On loop scoping: pytest-asyncio gives each test its own event loop, and an
async engine's pooled connections are bound to the loop that opened them. So
the engine fixture is function-scoped, and the once-per-session schema setup
runs inside its own short-lived loop via asyncio.run() rather than as a
session-scoped async fixture -- which would be created in the first test's
loop and then outlive it.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Point settings at the test database before anything imports them.
TEST_DB_NAME = os.environ.get("TEST_DB_NAME", "hub_posting_test")
_dev_url = os.environ.get(
    "DATABASE_URL", "postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub"
)
SERVER_URL = _dev_url.rsplit("/", 1)[0] + "/"
TEST_DATABASE_URL = SERVER_URL + TEST_DB_NAME
#: CREATE and DROP DATABASE need a connection to some other database.
ADMIN_URL = SERVER_URL + "postgres"

#: What the Alembic baseline creates; the schema needs CITEXT and the quote
#: search unaccent.
EXTENSIONS = ("citext", "unaccent", "vector")

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("DRY_RUN", "true")
os.environ.setdefault("APP_TIMEZONE", "America/New_York")
os.environ.setdefault(
    "CREDENTIAL_ENCRYPTION_KEY", "7Nn0kXN3v3rUseThisKeyInProduction0123456789="
)
os.environ.setdefault("SESSION_SECRET", "test-session-secret")

from hub.posting.config import get_settings  # noqa: E402

get_settings.cache_clear()

from hub.posting import models  # noqa: E402,F401  (registers the models)
from hub.posting.database import Base  # noqa: E402


async def _build_schema() -> None:
    admin = create_async_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"))
        await conn.execute(text(f"CREATE DATABASE {TEST_DB_NAME} ENCODING 'UTF8'"))
    await admin.dispose()

    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.begin() as conn:
        for name in EXTENSIONS:
            await conn.execute(text(f"CREATE EXTENSION IF NOT EXISTS {name}"))
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def _drop_database() -> None:
    admin = create_async_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"))
    await admin.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    """Create the schema once, drop it at the end.

    Synchronous on purpose: asyncio.run gives this its own loop that is closed
    before any test starts, so no connection outlives it.
    """
    asyncio.run(_build_schema())
    yield
    asyncio.run(_drop_database())


@pytest_asyncio.fixture
async def engine(database) -> AsyncIterator:
    """A fresh engine per test, disposed inside the test's own loop."""
    test_engine = create_async_engine(TEST_DATABASE_URL, poolclass=None)
    try:
        yield test_engine
    finally:
        await test_engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def bind_app_sessionmaker(engine, monkeypatch):
    """Point the app's global SessionLocal at this test's engine.

    Code that opens its own session -- the scheduler's rehydrate and _fire,
    automation reconcile and token refresh -- goes through app.database.SessionLocal. Left
    alone that is bound to a module-level engine whose pooled connections
    would outlive each test's event loop, which surfaces later as "Event loop
    is closed".

    Each module is patched by name as well as the origin, because they import
    the symbol (``from app.database import SessionLocal``) rather than the
    module, so rebinding it on app.database alone would not reach them. A new
    module that opens its own session has to be added here.
    """
    import hub.posting.database as database
    import hub.posting.services.automation_service as automation_module
    import hub.posting.services.scheduler_service as scheduler_module
    import hub.posting.services.token_refresh as token_refresh_module

    maker = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", maker)
    monkeypatch.setattr(scheduler_module, "SessionLocal", maker)
    monkeypatch.setattr(automation_module, "SessionLocal", maker)
    monkeypatch.setattr(token_refresh_module, "SessionLocal", maker)


@pytest_asyncio.fixture
async def session(engine) -> AsyncIterator:
    """A session against empty tables.

    Rows are deleted rather than rolled back because the code under test
    commits -- the scheduler's claim has to be visible to other connections.

    One TRUNCATE of every table: transactional on PostgreSQL (MySQL's was
    DDL that committed mid-cleanup, hence the old DELETE loop). Ids are
    deliberately not restarted: the scheduler is process-wide and keeps jobs
    named by post id from earlier tests, so a reused id finds another test's
    job. Tests must not assume specific row ids.
    """
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} CASCADE"))

    maker = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with maker() as s:
        yield s


@pytest_asyncio.fixture
async def author(session):
    from hub.posting.models import Author

    row = Author(name="Test Author", biography="For tests")
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


@pytest_asyncio.fixture
async def quotes(session, author):
    """Five active quotes, none ever posted."""
    from hub.posting.models import Quote

    rows = [
        Quote(text=f"Test quote number {i}.", author_id=author.id, status="active")
        for i in range(1, 6)
    ]
    session.add_all(rows)
    await session.commit()
    for row in rows:
        await session.refresh(row)
    return rows


@pytest.fixture(autouse=True)
def fresh_login_throttle(monkeypatch):
    """A clean throttle per test.

    It is process-wide state by design (one worker), so without this a test
    that submits a wrong password leaves failures behind for the next one.
    """
    from hub.posting import security
    from hub.posting.routes import auth

    throttle = security.LoginThrottle()
    # raising=False so the fixture does not mask the real assertion when the
    # suite is run against a checkout that predates the throttle.
    monkeypatch.setattr(security, "login_throttle", throttle, raising=False)
    monkeypatch.setattr(auth, "login_throttle", throttle, raising=False)
    return throttle
