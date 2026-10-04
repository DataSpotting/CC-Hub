"""Meme templates: saved, listed, served behind the login, and deleted."""

from __future__ import annotations

import io

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import settings


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


async def _client(app_main, login: bool):
    transport = ASGITransport(app=app_main.app)
    client = AsyncClient(transport=transport, base_url="http://testserver", follow_redirects=False)
    if login:
        await client.post("/login", data={"password": "test-pw", "next": "/"})
    return client


@pytest_asyncio.fixture
async def app_main(engine, monkeypatch):
    from app import main
    from app import security

    async def noop():
        return None

    monkeypatch.setattr(main.scheduler_service, "start", noop)
    monkeypatch.setattr(main.scheduler_service, "stop", noop)
    monkeypatch.setattr(main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    return main


@pytest_asyncio.fixture
async def client(app_main):
    c = await _client(app_main, login=True)
    yield c
    await c.aclose()


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (120, 90), (200, 30, 30)).save(buffer, "PNG")
    return buffer.getvalue()


async def test_a_template_is_saved_listed_served_and_deleted(client, media):
    response = await client.post(
        "/api/memes/templates",
        files={"image": ("drake.png", _png(), "image/png")},
        data={"name": "  Drake  "},
    )
    assert response.status_code == 201
    template = response.json()["template"]
    assert template["name"] == "Drake"
    stored = list((media / "memes").iterdir())
    assert len(stored) == 1

    listing = (await client.get("/api/memes/templates")).json()["templates"]
    assert [t["id"] for t in listing] == [template["id"]]
    served = await client.get(template["url"])
    assert served.status_code == 200 and served.content == stored[0].read_bytes()

    assert (await client.post(f"/api/memes/templates/{template['id']}/delete")).json()["ok"]
    assert list((media / "memes").iterdir()) == []
    assert (await client.get("/api/memes/templates")).json()["templates"] == []


async def test_a_file_that_is_not_a_picture_is_refused(client, media):
    response = await client.post(
        "/api/memes/templates", files={"image": ("x.png", b"not an image", "image/png")}
    )
    assert response.status_code == 400
    assert list((media / "memes").iterdir()) == []


async def test_a_bad_id_cannot_reach_a_file(client, media):
    for bad in ("../../etc", "ZZZZ", "0" * 31):
        response = await client.post(f"/api/memes/templates/{bad}/delete")
        assert response.status_code == 404


async def test_a_malformed_stored_entry_is_skipped(client, session, media):
    from services import settings_service

    await settings_service._write(session, "meme_templates", {"templates": [
        {"id": "x", "name": "bad id", "file": "a.png"},
        {"id": "a" * 32, "name": "bad file", "file": "../../secret.png"},
        {"id": "b" * 32, "name": "Fine", "file": "c" * 32 + ".png"},
        "not a dict",
    ]})
    listing = (await client.get("/api/memes/templates")).json()["templates"]
    assert [t["name"] for t in listing] == ["Fine"]


async def test_templates_and_their_pictures_need_the_login(app_main, media):
    anonymous = await _client(app_main, login=False)
    try:
        headers = {"Accept": "application/json"}
        assert (await anonymous.get("/api/memes/templates", headers=headers)).status_code == 401
        response = await anonymous.post("/api/memes/templates", headers=headers,
                                        files={"image": ("a.png", _png(), "image/png")})
        assert response.status_code == 401
        (media / "memes" / ("d" * 32 + ".png")).write_bytes(_png())
        response = await anonymous.get("/media/memes/" + "d" * 32 + ".png", headers=headers)
        assert response.status_code == 401
    finally:
        await anonymous.aclose()


async def test_the_meme_maker_is_on_compose(client):
    html = (await client.get("/compose")).text
    assert 'id="meme-maker"' in html
    assert 'id="make-meme"' in html
    assert "js/meme_maker.js" in html
