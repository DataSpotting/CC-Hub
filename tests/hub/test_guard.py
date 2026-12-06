"""The hub's one guard: hosts, cross-site posts, and posting's login for every part."""
from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hub import main
from hub.core import guard
from hub.metrics.config import Settings as MetricsSettings
from hub.posting.config import settings as posting_settings
from hub.posting.security import (
    SESSION_COOKIE,
    hash_password,
    issue_session_token,
    login_throttle,
)

PASSWORD = "correct horse battery staple"
HOME = "192.168.1.208:8001"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(posting_settings, "session_secret", "hub-guard-test-secret-0123456789")
    monkeypatch.setattr(posting_settings, "admin_password_hash", hash_password(PASSWORD))
    monkeypatch.setattr(posting_settings, "allowed_hosts", HOME)
    login_throttle._failures.clear()
    login_throttle._all.clear()


def _client(base_url: str = f"http://{HOME}") -> httpx.AsyncClient:
    metrics = MetricsSettings(_env_file=None, database_url="postgresql+asyncpg://hub:x@127.0.0.1:5433/none")
    app = main.build(metrics=metrics, pull_loop=False)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


@pytest.fixture
async def hub(configured):
    async with _client() as client:
        yield client


def _logged_in(client: httpx.AsyncClient) -> None:
    client.cookies.set(SESSION_COOKIE, issue_session_token())


def _next(response) -> str:
    return parse_qs(urlsplit(response.headers["location"]).query)["next"][0]


# --- Hosts and origins -------------------------------------------------------------


async def test_only_local_names_and_the_listed_host_with_its_port_are_answered(hub):
    assert (await hub.get("/health")).status_code == 200
    assert (await hub.get("/health", headers={"host": "127.0.0.1:8080"})).status_code == 200
    for wrong in ("evil.example", "192.168.1.208:9000", "192.168.1.208"):
        assert (await hub.get("/health", headers={"host": wrong})).status_code == 403, wrong
    # Refused before anything else: a wrong host is not even sent to the login.
    assert (await hub.get("/curator/", headers={"host": "evil.example"})).status_code == 403


async def test_a_post_from_another_site_is_refused_even_when_logged_in(hub):
    _logged_in(hub)
    # An address no part has, so what answers after the guard is a plain 404.
    assert (await hub.post("/curator/nope", headers={"origin": "http://evil.example"})).status_code == 403
    assert (await hub.post("/curator/nope", headers={"origin": "http://192.168.1.208:9000"})).status_code == 403
    assert (await hub.post("/curator/nope", headers={"referer": f"https://{HOME}/curator/"})).status_code == 404
    assert (await hub.post("/curator/nope")).status_code == 404  # the hub's own calls send neither
    # Posting is covered too: its forms were only SameSite-protected behind Cloudflare.
    assert (await hub.post("/logout", headers={"origin": "http://evil.example"})).status_code == 403


@pytest.mark.parametrize("headers", [
    {"origin": "https://evil.example"},
    {"origin": "null"},  # what a sandboxed or file:// page sends
    {"origin": "http://127.0.0.1:3000"},  # another local site is another site
    {"referer": "https://evil.example/page"},
])
async def test_every_cross_site_form_is_refused_on_localhost_too(configured, headers):
    async with _client("http://127.0.0.1:8080") as client:
        _logged_in(client)
        assert (await client.post("/curator/nope", headers=headers)).status_code == 403
        assert (await client.post("/metrics/nope", headers=headers)).status_code == 403


def test_host_and_origin_rules():
    assert guard.host_allowed("LOCALHOST:8080", set())
    assert guard.host_allowed("[::1]:8080", set())
    assert not guard.host_allowed("localhost.evil.example", set())
    assert guard.host_allowed("192.168.1.208:8001", {"192.168.1.208:8001"})
    assert not guard.host_allowed("", set())


# --- One login ----------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["/curator", "/metrics"])
async def test_without_the_login_a_part_sends_pages_to_it_and_refuses_the_rest(hub, prefix):
    page = await hub.get(f"{prefix}/nope?x=1")
    assert page.status_code == 303 and page.headers["location"].startswith("/login?")
    assert _next(page) == f"{prefix}/nope?x=1"
    assert (await hub.post(f"{prefix}/nope")).status_code == 401  # a redirected POST loses its form
    assert (await hub.get(f"{prefix}/api/anything")).status_code == 401  # a script wants a status
    assert (await hub.get(f"{prefix}/healthz")).text == "ok"
    assert (await hub.get(f"{prefix}/static/{'curator.css' if prefix == '/curator' else 'app.css'}")).status_code == 200


@pytest.mark.parametrize("prefix", ["/curator", "/metrics"])
async def test_posting_s_session_opens_every_part(hub, prefix):
    _logged_in(hub)
    assert (await hub.get(f"{prefix}/nope")).status_code == 404  # past the guard, to the part itself


async def test_a_forged_session_is_not_a_login(hub):
    hub.cookies.set(SESSION_COOKIE, "forged.cookie.value")
    assert (await hub.get("/curator/nope")).status_code == 303


async def test_no_export_is_left_open_and_a_bearer_token_opens_nothing(hub):
    # The exports the metrics part pulled over HTTP are function calls now: the addresses need
    # the login like any other, and neither part answers them.
    assert (await hub.get("/curator/api/export/ping")).status_code == 401
    assert (await hub.get("/api/export/ping")).status_code == 404
    token = {"authorization": "Bearer anything"}
    assert (await hub.get("/curator/posts", headers=token)).status_code == 303


async def test_logging_in_once_returns_to_the_part_that_asked(hub):
    page = await hub.get("/metrics/videos?period=7")
    r = await hub.post("/login", data={"password": PASSWORD, "next": _next(page)},
                       headers={"origin": f"http://{HOME}"})
    assert r.status_code == 303 and r.headers["location"] == "/metrics/videos?period=7"
    assert "Secure" not in r.headers["set-cookie"]  # plain http on the home network and WireGuard
    assert (await hub.get("/curator/nope")).status_code == 404


async def test_the_cookie_is_secure_only_over_https(configured):
    async with _client(f"https://{HOME}") as client:
        r = await client.post("/login", data={"password": PASSWORD, "next": "/"})
    assert r.status_code == 303 and "Secure" in r.headers["set-cookie"]


async def test_posting_still_guards_its_own_pages(hub):
    r = await hub.get("/posts", headers={"accept": "text/html"})  # a browser; a script gets a 401
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
