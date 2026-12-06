"""Curator test fixtures.

The tests run against a real PostgreSQL database, ``hub_curator_test``,
created once per run on the server ``DATABASE_URL`` names and dropped at the
end. Each test starts from empty tables with ids from 1 (``TRUNCATE ...
RESTART IDENTITY``), as the per-test SQLite files of the standalone edition
gave it, so no test can see another's rows.

On loop scoping: an async engine's connections belong to the loop that
opened them, so each test configures and disposes its own engine, and the
once-per-run schema setup runs in its own ``asyncio.run()``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import datetime

# Before anything reads settings: never pick up a developer's .env
# keys, and never start the scheduler inside a test.
os.environ["NEWSAPI_KEY"] = ""
os.environ["RUN_JOBS_IN_SERVER"] = "false"
os.environ["APP_TIMEZONE"] = "America/Chicago"

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

TEST_DB_NAME = os.environ.get("CURATOR_TEST_DB_NAME", "hub_curator_test")
_dev_url = os.environ.get("DATABASE_URL", "postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub")
SERVER_URL = _dev_url.rsplit("/", 1)[0] + "/"
TEST_DATABASE_URL = SERVER_URL + TEST_DB_NAME
#: CREATE and DROP DATABASE need a connection to some other database.
ADMIN_URL = SERVER_URL + "postgres"
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from hub.curator import database, models  # noqa: E402,F401  (models registers the tables)
from hub.curator.config import get_settings  # noqa: E402

get_settings.cache_clear()


async def _build_schema() -> None:
    admin = create_async_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"))
        await conn.execute(text(f"CREATE DATABASE {TEST_DB_NAME} ENCODING 'UTF8'"))
    await admin.dispose()
    engine = create_async_engine(TEST_DATABASE_URL)
    async with engine.begin() as conn:
        # Headline and trend embeddings are pgvector columns (the baseline migration
        # creates the extension in a real database).
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(database.Base.metadata.create_all)
    await engine.dispose()


async def _drop_database() -> None:
    admin = create_async_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)"))
    await admin.dispose()


@pytest.fixture(scope="session", autouse=True)
def test_database():
    asyncio.run(_build_schema())
    yield
    asyncio.run(_drop_database())

#: A fixed "now" for anything that depends on the clock.
NOW = datetime(2026, 9, 29, 15, 0, 0)

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture_bytes(name: str) -> bytes:
    with open(os.path.join(FIXTURES, name), "rb") as handle:
        return handle.read()


@pytest_asyncio.fixture
async def db() -> AsyncIterator:
    maker = database.configure(TEST_DATABASE_URL)
    tables = ", ".join(t.name for t in database.Base.metadata.sorted_tables)
    async with database.engine().begin() as conn:
        # A connection an earlier test left open in a transaction (a background
        # send, an engine it made itself) holds locks the TRUNCATE would wait on
        # for ever. Each test had its own SQLite file before, so it never mattered.
        await conn.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"))
        await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    try:
        yield maker
    finally:
        await database.dispose()


@pytest.fixture(autouse=True)
def no_real_posting(monkeypatch):
    """Posting is a fake in every curator test: the real one is the posting part's
    database, which these tests never touch. A test that wants to look at what was
    handed over passes its own ``FakeDroplet`` client."""
    from hub.curator import handoff
    from tests.curator.fakes import FakeDroplet

    monkeypatch.setattr(handoff, "LocalPosting", FakeDroplet)


@pytest.fixture(autouse=True)
def media_folder(tmp_path, monkeypatch):
    """Photos go to the test's own folder, never the developer's data/media."""
    from hub.curator import media

    folder = tmp_path / "media"
    monkeypatch.setattr(media, "media_dir", lambda: folder)
    return folder


@pytest_asyncio.fixture
async def session(db) -> AsyncIterator:
    async with db() as s:
        yield s


@pytest.fixture
def settings():
    return get_settings().model_copy(update={"newsapi_key": "", "run_jobs_in_server": False})


@pytest_asyncio.fixture
async def web(db, settings, monkeypatch) -> AsyncIterator[httpx.AsyncClient]:
    """The web app, reached on localhost as a browser on the same machine would."""
    from hub.curator import web as web_module
    from hub.curator.jobs import CuratorScheduler
    from hub.curator.web import app

    # The Articles page says whether Ollama answers; never ask a real one.
    async def no_ollama(timeout: float = 2.0) -> bool:
        return False

    monkeypatch.setattr(web_module, "ollama_probe", no_ollama)
    monkeypatch.setattr(web_module, "_ollama_seen", {})
    app.state.scheduler = CuratorScheduler(settings)
    app.state.send_tasks = set()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8001", follow_redirects=False
    ) as client:
        yield client
    # A send started by the test finishes inside it, not in the next test's database.
    from hub.curator import posting

    await posting.wait_for(app.state.send_tasks)


@pytest.fixture
def ollama_on(monkeypatch) -> None:
    """Ollama answers its model list: the Draft buttons check before drafting."""
    from hub.curator import web as web_module

    async def answers(timeout: float = 2.0) -> bool:
        return True

    monkeypatch.setattr(web_module, "ollama_probe", answers)


def mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def no_embedding(handler):
    """A fake Ollama with no embedding model: ``/api/embed`` answers as Ollama
    does for a model not pulled, and the wrapped chat fake never sees it.

    Scoring folds same-story copies first (``curator.stories``), embedding the
    headlines; a chat-only fake would count that request as a chat."""
    def wrapped(request):
        if request.url.path == "/api/embed":
            return httpx.Response(404, json={"error": "model not found"})
        return handler(request)

    return wrapped


async def make_source(session, name="Test Feed", *, source_type="rss",
                      config=None, credibility=0.8, is_active=True):
    from hub.curator.models import Source

    source = Source(
        name=name,
        source_type=source_type,
        config=config if config is not None else {"url": f"https://example.com/{name}.xml"},
        credibility=credibility,
        is_active=is_active,
    )
    session.add(source)
    await session.commit()
    return source


async def make_article(session, source, title="A story", *, url=None, fetched_at=NOW,
                       summary="Something happened.", duplicate_of_id=None):
    from hub.curator.ingest import normalise_url, title_hash, url_hash
    from hub.curator.models import Article

    url = normalise_url(url or f"https://example.com/{abs(hash(title))}")
    article = Article(
        title=title,
        url=url,
        url_hash=url_hash(url),
        title_hash=title_hash(title),
        source_id=source.id,
        summary=summary,
        fetched_at=fetched_at,
        duplicate_of_id=duplicate_of_id,
    )
    session.add(article)
    await session.commit()
    return article


async def rate_source(session, source, *, reliability=0.9, lean=0.0, label="High",
                      lean_label="Least Biased", provider="mbfc", provider_id=None):
    """Give ``source`` an outside rating, as a bridged or matched outlet would have."""
    from hub.curator.models import OutletRating
    from hub.curator.ratings.normalise import name_key

    rating = OutletRating(
        provider=provider,
        provider_id=provider_id or f"t{source.id}",
        outlet_name=source.name,
        name_key=name_key(source.name),
        lean=lean_label,
        lean_score=lean,
        reliability=label,
        reliability_score=reliability,
        retrieved_at=NOW,
    )
    session.add(rating)
    await session.flush()
    source.outlet_rating_id = rating.id
    await session.commit()
    return rating


async def make_rated_source(session, name="Test Feed", *, reliability=0.9, **kwargs):
    """A source whose articles the scorer will pick up."""
    source = await make_source(session, name, **kwargs)
    await rate_source(session, source, reliability=reliability)
    return source
