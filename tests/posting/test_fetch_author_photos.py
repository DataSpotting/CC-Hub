"""scripts/fetch_author_photos.py: one command instead of a button per author."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hub.posting.config import settings
from hub.posting.models import Author, AuthorImage
from hub.posting.services import wikipedia_images
from tests.posting.test_wikipedia_images import _commons, _jpeg, _wikipedia


def _load_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "posting" / "fetch_author_photos.py"
    spec = importlib.util.spec_from_file_location("fetch_author_photos", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def script(engine, tmp_path, monkeypatch):
    module = _load_script()
    monkeypatch.setattr(settings, "media_root", tmp_path)
    monkeypatch.setattr(
        module, "SessionLocal", async_sessionmaker(bind=engine, expire_on_commit=False)
    )
    monkeypatch.setattr(module.wikiquote, "REQUEST_INTERVAL", 0)
    return module


def _serve(monkeypatch, *, licence_for=None, broken=()):
    """A fake Wikipedia/Commons keyed on the page title being looked up."""
    licence_for = licence_for or {}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        title = request.url.params.get("titles", "")
        if host == "en.wikipedia.org":
            if title in broken:
                raise httpx.ConnectError("boom", request=request)
            if title == "No Page":
                return httpx.Response(200, json=_wikipedia(missing=True))
            return httpx.Response(200, json=_wikipedia(lead=f"{title}.jpg"))
        if host == "commons.wikimedia.org":
            name = title.removeprefix("File:").removesuffix(".jpg")
            return httpx.Response(200, json=_commons(licence_for.get(name, "CC0")))
        return httpx.Response(200, content=_jpeg())

    monkeypatch.setattr(
        wikipedia_images,
        "build_client",
        lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def _args(**overrides):
    values = {"field": None, "author": None, "limit": 0, "dry_run": False}
    values.update(overrides)
    return argparse.Namespace(**values)


async def _authors(session, *names, field=None):
    rows = [Author(name=name, field=field) for name in names]
    session.add_all(rows)
    await session.commit()
    return rows


async def _photo_counts(session):
    await session.rollback()
    rows = (await session.execute(select(AuthorImage.author_id))).scalars().all()
    return len(rows)


async def test_only_authors_without_a_photo_are_fetched(script, session, monkeypatch, capsys):
    _serve(monkeypatch)
    _plain, has = await _authors(session, "Plain One", "Has Photo")
    session.add(AuthorImage(author_id=has.id, image_path="/x/y.jpg", file_name="mine.jpg"))
    await session.commit()

    assert await script.run(_args()) == 0

    out = capsys.readouterr().out
    assert "Plain One" in out and "Has Photo" not in out
    await session.rollback()
    rows = (await session.execute(select(AuthorImage))).scalars().all()
    assert sorted(r.file_name for r in rows) == ["Plain One.jpg", "mine.jpg"]


async def test_a_dry_run_writes_nothing(script, session, monkeypatch, capsys, tmp_path):
    _serve(monkeypatch)
    await _authors(session, "Dry Author")

    assert await script.run(_args(dry_run=True)) == 0

    out = capsys.readouterr().out
    assert "would add" in out and "Nothing was written" in out
    assert await _photo_counts(session) == 0
    assert not (tmp_path / "authors").exists() or not list((tmp_path / "authors").rglob("*.jpg"))


async def test_unusable_authors_are_reported_and_the_rest_still_run(
    script, session, monkeypatch, capsys
):
    _serve(monkeypatch, licence_for={"Fair Use": "Fair use"}, broken={"Offline"})
    await _authors(session, "Good One", "No Page", "Fair Use", "Offline", "Also Good")

    assert await script.run(_args()) == 0

    out = capsys.readouterr().out
    assert "no page called" in out
    assert "not freely licensed" in out
    assert "Could not reach Wikipedia" in out  # the network failure did not stop the run
    assert "Added 2 photo(s)" in out
    assert await _photo_counts(session) == 2


async def test_author_flag_targets_one_even_if_they_have_photos(script, session, monkeypatch, capsys):
    _serve(monkeypatch)
    (author,) = await _authors(session, "Redo Me")
    session.add(AuthorImage(author_id=author.id, image_path="/x/y.jpg", file_name="old.jpg"))
    await session.commit()

    assert await script.run(_args(author="Redo Me")) == 0
    assert "added" in capsys.readouterr().out
    assert await _photo_counts(session) == 2

    assert await script.run(_args(author="Nobody Here")) == 1


async def test_field_and_limit_narrow_the_run(script, session, monkeypatch, capsys):
    _serve(monkeypatch)
    await _authors(session, "Pol A", "Pol B", field="Politics")
    await _authors(session, "Sci A", field="Science")

    assert await script.run(_args(field="Politics", limit=1)) == 0
    out = capsys.readouterr().out
    assert "1 author(s)" in out and "Sci A" not in out
    assert await _photo_counts(session) == 1


async def test_an_unknown_field_is_refused(script, capsys):
    assert await script.run(_args(field="Astrology")) == 1
    assert "not a field" in capsys.readouterr().out
