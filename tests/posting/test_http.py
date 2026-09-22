"""HTTP-level behaviour: the auth gate on every route.

Exercised through the real ASGI app so the dependency wiring is covered, not
just the helper functions.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

PAGES = ["/", "/compose", "/quotes", "/authors", "/automation", "/settings"]
API_ENDPOINTS = [
    ("POST", "/api/posts/1/cancel"),
    ("POST", "/api/posts/1/retry"),
    ("POST", "/api/quotes/1/delete"),
    ("POST", "/api/quotes/1/reset-cooldown"),
    ("POST", "/api/authors/1/delete"),
    ("POST", "/api/author-images/1/delete"),
    ("POST", "/api/credentials/bluesky/test"),
    ("POST", "/api/recurring/1/stop"),
    ("POST", "/automation"),
    ("POST", "/api/automation/preview"),
    ("GET", "/api/scheduler/status"),
]


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    """The real app, with the scheduler stubbed out.

    Starting a real scheduler here would register jobs against whatever is in
    the test database and fire them mid-test.
    """
    from app import main as app_main

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)

    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as c:
        yield c


async def test_health_needs_no_login(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_the_login_page_is_reachable(client):
    response = await client.get("/login")
    assert response.status_code == 200
    assert "password" in response.text.lower()


@pytest.mark.parametrize("path", PAGES)
async def test_pages_redirect_to_login_when_logged_out(client, path):
    response = await client.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize(("method", "path"), API_ENDPOINTS)
async def test_api_endpoints_401_when_logged_out(client, method, path):
    """API callers get 401, not a redirect: a redirect to an HTML login page
    is a useless answer to a fetch()."""
    response = await client.request(method, path, headers={"Accept": "application/json"})
    assert response.status_code == 401


async def test_wrong_password_is_rejected(client):
    response = await client.post("/login", data={"password": "wrong", "next": "/"})
    assert response.status_code == 401
    assert "smp_session" not in response.cookies


async def test_login_then_access(client, monkeypatch):
    from app import security

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )

    response = await client.post("/login", data={"password": "test-pw", "next": "/"})
    assert response.status_code == 303
    assert "smp_session" in response.cookies

    page = await client.get("/", headers={"Accept": "text/html"})
    assert page.status_code == 200
    assert "Dashboard" in page.text


async def test_logout_clears_the_session(client, monkeypatch):
    from app import security

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    await client.post("/login", data={"password": "test-pw", "next": "/"})

    await client.post("/logout")
    response = await client.get("/", headers={"Accept": "text/html"})
    assert response.status_code == 303


async def test_generated_media_is_public(client, tmp_path, monkeypatch):
    """Instagram will need to fetch card images from a public URL, so these
    are deliberately not behind the session cookie."""
    from app.routes import media

    monkeypatch.setattr(media.settings, "media_root", tmp_path)
    generated = tmp_path / "generated"
    generated.mkdir(parents=True)
    (generated / "card.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    response = await client.get("/media/generated/card.png")
    assert response.status_code == 200


async def test_author_photos_are_not_public(client, tmp_path, monkeypatch):
    from app.routes import media

    monkeypatch.setattr(media.settings, "media_root", tmp_path)
    authors = tmp_path / "authors" / "1"
    authors.mkdir(parents=True)
    (authors / "photo.jpg").write_bytes(b"jpeg")

    response = await client.get(
        "/media/authors/1/photo.jpg", headers={"Accept": "application/json"}
    )
    assert response.status_code == 401


@pytest.mark.parametrize("escape", ["../../.env", "..%2f..%2f.env", "/etc/passwd"])
async def test_media_traversal_is_refused(client, escape):
    response = await client.get(f"/media/generated/{escape}")
    assert response.status_code == 404
