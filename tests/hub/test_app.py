"""The hub as one app: each part answers under its own prefix, and one lifespan starts them all."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from hub import main
from hub.core import mount
from hub.metrics.config import Settings as MetricsSettings


def _metrics_settings() -> MetricsSettings:
    return MetricsSettings(_env_file=None, database_url="postgresql+asyncpg://hub:x@127.0.0.1:5433/none")


@pytest.fixture
async def hub():
    app = main.build(metrics=_metrics_settings(), pull_loop=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        yield client


async def test_each_part_answers_under_its_own_prefix(hub):
    assert (await hub.get("/health")).json()["status"] == "ok"  # posting, at the root
    assert (await hub.get("/curator/healthz")).text == "ok"
    assert (await hub.get("/metrics/healthz")).text == "ok"
    # Posting has no /healthz of its own: the prefixes are not leaking into it.
    assert (await hub.get("/healthz")).status_code == 404


async def test_a_prefix_without_its_slash_goes_to_the_part(hub):
    for prefix in ("/curator", "/metrics"):
        r = await hub.get(prefix)
        assert r.status_code == 307 and r.headers["location"].endswith(prefix + "/")


async def test_static_files_come_from_their_own_part(hub):
    assert (await hub.get("/curator/static/curator.css")).status_code == 200
    assert (await hub.get("/metrics/static/app.css")).status_code == 200
    assert (await hub.get("/static/app.css")).status_code == 200


async def test_one_lifespan_starts_every_part_and_stops_them_in_reverse(monkeypatch):
    events: list[str] = []

    def recorder(name):
        @asynccontextmanager
        async def lifespan(_app):
            events.append(f"start {name}")
            yield
            events.append(f"stop {name}")
        return lifespan

    pulling = asyncio.Event()

    async def serve(settings):
        events.append("pull loop")
        pulling.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            events.append("pull loop cancelled")
            raise

    async def tables_present(engine, schema):
        events.append("tables checked")

    monkeypatch.setattr(main.posting_app.router, "lifespan_context", recorder("posting"))
    monkeypatch.setattr(main.curator_app.router, "lifespan_context", recorder("curator"))
    monkeypatch.setattr(main.metrics_run, "serve", serve)
    monkeypatch.setattr(main.metrics_schema, "check", tables_present)
    app = main.build(metrics=_metrics_settings())

    async with app.router.lifespan_context(app):
        await asyncio.wait_for(pulling.wait(), 5)
    assert events == ["start posting", "start curator", "tables checked", "pull loop",
                      "pull loop cancelled", "stop curator", "stop posting"]


async def test_missing_metrics_tables_stop_the_hub_starting(monkeypatch):
    stopped: list[str] = []

    @asynccontextmanager
    async def posting(_app):
        try:
            yield
        finally:  # told of the failure that came after it started
            stopped.append("posting")

    async def no_tables(engine, schema):
        raise main.metrics_schema.SchemaMissing("Run `alembic upgrade head`.")

    monkeypatch.setattr(main.posting_app.router, "lifespan_context", posting)
    monkeypatch.setattr(main.curator_app.router, "lifespan_context", posting)
    monkeypatch.setattr(main.metrics_schema, "check", no_tables)
    app = main.build(metrics=_metrics_settings())
    with pytest.raises(main.metrics_schema.SchemaMissing):
        async with app.router.lifespan_context(app):
            pass
    assert stopped == ["posting", "posting"]  # what had started is stopped again


@pytest.mark.parametrize(("root", "path", "expected"), [
    ("", "/posts", "/posts"),
    ("/curator", "/posts?tab=sent", "/curator/posts?tab=sent"),
    ("/curator", "/", "/curator/"),
    ("/curator", "/curator/ratings", "/curator/ratings"),  # already carries it
    ("/curator", "/curator", "/curator"),
    ("/curator", "/curatorial", "/curator/curatorial"),     # a prefix of a word is not the prefix
    ("/curator", "https://example.com/x", "https://example.com/x"),
    ("/curator", "//example.com/x", "//example.com/x"),
    ("/curator", "#top", "#top"),
])
def test_url_puts_the_mount_prefix_in_front_of_the_parts_own_addresses(root, path, expected):
    token = mount._root.set(root)
    try:
        assert mount.url(path) == expected
    finally:
        mount._root.reset(token)
