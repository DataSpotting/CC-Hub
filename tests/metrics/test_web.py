"""The dashboard and admin pages, against seeded data, a fake Google and a fake posting app."""
import re
from datetime import date

import httpx
import pytest
from sqlalchemy import text

from hub.metrics import auth, vault
from hub.metrics.config import Settings
from hub.metrics.db import make_engine
from hub.metrics.web import app as web_app
from hub.metrics.web.app import create_app
from tests.metrics.dashboard_seed import LAST_DAY, NOW, seed

PASSWORD = "correct horse battery staple"
HASH = auth.hash_password(PASSWORD)
NEW_REFRESH = "1//new-refresh-token-DO-NOT-LEAK"


def web_settings(db: Settings, **over) -> Settings:
    data = db.model_dump()
    data.update(metrics_password_hash=HASH, metrics_session_secret="s" * 40, metrics_secret_key=vault.new_key(),
                youtube_client_id="cid", youtube_client_secret="old-secret", youtube_refresh_token="old-refresh",
                metrics_allowed_hosts="192.168.1.208:8002")
    data.update(over)
    return Settings(_env_file=None, **data)


class FakeGoogle:
    def __init__(self):
        self.good_refresh = {"old-refresh", NEW_REFRESH}

    def handle(self, request):
        if request.url.path.endswith("/token"):
            body = dict(httpx.QueryParams(request.content.decode()))
            if body.get("refresh_token") in self.good_refresh:
                return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
        if request.url.path.endswith("/channels"):
            return httpx.Response(200, json={"items": [{"id": "UC1", "snippet": {"title": "Cypher Report"}}]})
        return httpx.Response(404, json={})


def fake_posting(request):
    if request.headers.get("authorization") == "Bearer new-posting-token":
        return httpx.Response(200, json={"ok": True})
    return httpx.Response(401, text="wrong token")


@pytest.fixture
async def site(migrated, monkeypatch):
    # The pages count "the last 28 days" back from today; the seed's days end on LAST_DAY,
    # so today is the seed's. Read from the real clock these pages went empty a month on.
    monkeypatch.setattr(web_app, "now_utc", lambda: NOW)
    s = web_settings(migrated)
    seeded = seed(s)
    engine = make_engine(s)
    app = create_app(s, engine=engine, youtube_transport=httpx.MockTransport(FakeGoogle().handle),
                     posting_transport=httpx.MockTransport(fake_posting))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        yield client, s, engine, seeded
    await engine.dispose()


async def login(client):
    r = await client.post("/login", data={"password": PASSWORD, "next": "/"})
    assert r.status_code == 303 and auth.COOKIE_NAME in r.cookies
    return r


async def scalar(engine, sql, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar()


# ---- the guards -----------------------------------------------------------------


async def test_every_page_but_the_login_and_health_check_needs_the_password(site):
    client, *_ = site
    assert (await client.get("/healthz")).text == "ok"
    r = await client.get("/videos?period=7")
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fvideos%3Fperiod%3D7"
    assert (await client.post("/admin/pull", data={"source": "youtube"})).status_code == 401
    assert (await client.get("/login")).status_code == 200


async def test_a_wrong_password_is_refused_and_too_many_lock_the_address_out(site):
    client, *_ = site
    for _ in range(5):
        r = await client.post("/login", data={"password": "nope", "next": "/"})
        assert "Wrong+password" in r.headers["location"]
    r = await client.post("/login", data={"password": PASSWORD, "next": "/"})
    assert "Too+many" in r.headers["location"] and auth.COOKIE_NAME not in r.cookies


async def test_login_goes_back_only_to_a_page_of_this_site(site):
    client, *_ = site
    r = await client.post("/login", data={"password": PASSWORD, "next": "//evil.example/"})
    assert r.headers["location"] == "/"


async def test_an_unknown_host_and_a_cross_site_post_are_refused(site):
    client, *_ = site
    await login(client)
    assert (await client.get("/", headers={"host": "evil.example"})).status_code == 403
    assert (await client.get("/", headers={"host": "192.168.1.208:8002"})).status_code == 200
    r = await client.post("/admin/pull", data={"source": "youtube"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403


async def test_the_server_refuses_to_start_without_a_password(migrated):
    assert len(Settings(_env_file=None).web_problems()) == 2
    assert web_settings(migrated).web_problems() == []


# ---- the pages ------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/?period=7", "/?period=90", "/?period=365", "/?period=all", "/?period=bogus",
                                  "/videos", "/videos?kind=short&sort=lifetime&period=all", "/videos?sort=published",
                                  "/videos/vShort1", "/videos/vShort1?period=28", "/videos/vLong1", "/posts",
                                  "/posts?platform=mastodon&period=7", "/posts?period=all", "/admin", "/retention", "/retention?period=90",
                                  "/titles", "/titles?period=365", "/?by=quarter&period=all", "/?by=year&period=all",
                                  "/posts?by=day&period=365", "/posts?by=week&timing=all", "/posts?timing=28&platform=threads",
                                  "/videos?kind=live"])
async def test_every_page_renders(site, path):
    client, *_ = site
    await login(client)
    r = await client.get(path)
    assert r.status_code == 200, r.text[:500]
    assert "Traceback" not in r.text


async def test_the_overview_adds_up_the_daily_rows_of_the_period(site):
    client, s, engine, _ = site
    await login(client)
    expected = await scalar(engine, "SELECT SUM(views) FROM item_snapshot WHERE basis='daily' AND reading_date BETWEEN :a AND :b",
                            a=date(2026, 10, 3), b=LAST_DAY)
    page = (await client.get("/?period=28")).text
    views = re.search(r'<div class="label">Views</div>\s*<div class="value">([^<]+)</div>', page).group(1)
    assert views == (f"{expected:,}" if expected < 10_000 else f"{expected / 1000:.1f}K".replace(".0K", "K"))
    assert "Oct 3, 2026 – Oct 30, 2026" in page


async def test_text_from_the_platforms_is_shown_as_text_never_as_html(site):
    client, *_ = site
    await login(client)
    video = (await client.get("/videos/vShort1")).text
    assert "Union strike folk song &lt;b&gt;live&lt;/b&gt;" in video and "<b>live</b>" not in video
    assert "&lt;script&gt;x&lt;/script&gt;.example" in video and "<script>x" not in video
    posts = (await client.get("/posts")).text
    assert "&lt;i&gt;again&lt;/i&gt;" in posts and "<i>again</i>" not in posts
    admin = (await client.get("/admin")).text
    assert "&lt;b&gt;boom&lt;/b&gt;" in admin


async def test_a_video_shows_its_sources_referrers_searches_and_retention(site):
    client, *_ = site
    await login(client)
    page = (await client.get("/videos/vShort1")).text
    for expected in ("Shorts feed", "YouTube search", "facebook.com", "union strike song", "Audience still watching"):
        assert expected in page
    quiet = (await client.get("/videos/vLong1")).text
    assert "Not looked at yet" in quiet and "No curve yet" in quiet


async def test_an_unknown_video_is_a_404(site):
    client, *_ = site
    await login(client)
    assert (await client.get("/videos/nope")).status_code == 404
    assert (await client.get("/no-such-page")).status_code == 404


async def test_the_pages_work_before_any_data_has_arrived(migrated):
    s = web_settings(migrated)
    engine = make_engine(s)
    app = create_app(s, engine=engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        await login(client)
        for path in ("/", "/videos", "/posts", "/admin", "/videos/x"):
            r = await client.get(path)
            assert r.status_code in (200, 404) and "Traceback" not in r.text
        assert "No YouTube data yet" in (await client.get("/")).text
    await engine.dispose()


# ---- the admin page: keys -------------------------------------------------------


async def test_a_new_youtube_sign_in_is_checked_saved_encrypted_and_used_but_never_shown(site):
    client, s, engine, _ = site
    await login(client)
    r = await client.post("/admin/keys/youtube", data={"YOUTUBE_REFRESH_TOKEN": NEW_REFRESH})
    assert "Saved" in r.headers["location"] and "Cypher+Report" in r.headers["location"]
    stored = await scalar(engine, "SELECT ciphertext FROM app_secret WHERE name='YOUTUBE_REFRESH_TOKEN'")
    assert NEW_REFRESH not in stored
    current, problems = await vault.effective_settings(engine, s)
    assert current.youtube_refresh_token == NEW_REFRESH and current.youtube_client_secret == "old-secret" and not problems
    page = (await client.get("/admin")).text
    assert NEW_REFRESH not in page and "old-refresh" not in page and "old-secret" not in page
    assert vault.fingerprint(NEW_REFRESH) in page


async def test_a_sign_in_google_refuses_is_not_saved_unless_asked(site):
    client, s, engine, _ = site
    await login(client)
    r = await client.post("/admin/keys/youtube", data={"YOUTUBE_REFRESH_TOKEN": "1//revoked"})
    assert "Not+saved" in r.headers["location"]
    assert await scalar(engine, "SELECT COUNT(*) FROM app_secret") == 0
    r = await client.post("/admin/keys/youtube", data={"YOUTUBE_REFRESH_TOKEN": "1//revoked", "save_anyway": "1"})
    assert "Saved" in r.headers["location"]
    assert await scalar(engine, "SELECT COUNT(*) FROM app_secret") == 1


async def test_the_posting_token_is_checked_against_the_posting_app(site):
    client, s, engine, _ = site
    await login(client)
    r = await client.post("/admin/keys/posting", data={"POSTING_API_TOKEN": "wrong"})
    assert "Not+saved" in r.headers["location"]
    r = await client.post("/admin/keys/posting", data={"POSTING_API_TOKEN": "new-posting-token"})
    assert "accepted" in r.headers["location"]
    assert (await vault.effective_settings(engine, s))[0].posting_api_token == "new-posting-token"
    await client.post("/admin/keys/posting/forget")
    assert (await vault.effective_settings(engine, s))[0].posting_api_token == "test-token"


async def test_keys_cannot_be_saved_without_the_encryption_key_and_a_wrong_key_falls_back(migrated):
    s = web_settings(migrated, metrics_secret_key="")
    engine = make_engine(s)
    try:
        with pytest.raises(vault.VaultError):
            await vault.save(engine, s, {"POSTING_API_TOKEN": "x"}, LAST_DAY)
        other = web_settings(migrated)
        await vault.save(engine, other, {"POSTING_API_TOKEN": "saved-token"}, LAST_DAY)
        current, problems = await vault.effective_settings(engine, web_settings(migrated))  # a different key
        assert current.posting_api_token == "test-token" and "cannot be read" in problems[0]
    finally:
        await engine.dispose()


async def test_a_value_with_spaces_inside_is_refused(site):
    client, *_ = site
    await login(client)
    r = await client.post("/admin/keys/posting", data={"POSTING_API_TOKEN": "two words"})
    assert "does+not+look+right" in r.headers["location"]


# ---- the admin page: pull now -----------------------------------------------------


async def test_pull_now_leaves_one_request_that_the_puller_takes_once(site):
    from hub.metrics.run import take_requests

    client, s, engine, _ = site
    await login(client)
    await client.post("/admin/pull", data={"source": "youtube"})
    await client.post("/admin/pull", data={"source": "youtube"})  # pressed twice: still one pull
    assert await scalar(engine, "SELECT COUNT(*) FROM pull_request") == 1
    assert await take_requests(engine) == {"youtube"}
    assert await take_requests(engine) == set()
    assert "started" in (await client.get("/admin")).text


async def test_the_puller_uses_a_key_saved_on_the_admin_page(site):
    from hub.metrics.run import current_settings

    client, s, engine, _ = site
    await vault.save(engine, s, {"YOUTUBE_REFRESH_TOKEN": NEW_REFRESH}, LAST_DAY)
    assert (await current_settings(engine, s)).youtube_refresh_token == NEW_REFRESH


# ---- the setup script --------------------------------------------------------------


def test_the_setup_script_replaces_the_password_but_never_the_encryption_key():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("dashboard_setup", Path(__file__).resolve().parents[2] / "scripts" / "metrics" / "dashboard_setup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    first, written = module.updated(["METRICS_DB_PASSWORD=x\n", "YOUTUBE_CLIENT_ID=y"], "scrypt:hash1")
    assert written == ["METRICS_PASSWORD_HASH", "METRICS_SESSION_SECRET", "METRICS_SECRET_KEY"]
    assert first[:2] == ["METRICS_DB_PASSWORD=x\n", "YOUTUBE_CLIENT_ID=y\n"]
    key = next(line for line in first if line.startswith("METRICS_SECRET_KEY="))
    vault.Fernet(key.split("=", 1)[1].strip().encode())  # a key Fernet accepts
    again, written = module.updated(first, "scrypt:hash2")
    assert written == ["METRICS_PASSWORD_HASH", "METRICS_SESSION_SECRET"]
    assert key in again and "METRICS_PASSWORD_HASH=scrypt:hash2\n" in again
    assert sum(line.startswith("METRICS_PASSWORD_HASH=") for line in again) == 1


async def test_a_video_shows_its_thumbnail_impressions_and_click_through(site):
    client, s, engine, _ = site
    await login(client)
    assert "no reach report for these days yet" in (await client.get("/videos/vShort1?period=28")).text
    async with engine.begin() as conn:
        # Two days of the reach report: 300 impressions at 10% and 100 at 2%, so 32 of 400 clicked.
        for day, shown, rate in ((date(2026, 10, 29), 300, 0.10), (date(2026, 10, 28), 100, 0.02)):
            sid = (await conn.execute(text(
                "SELECT s.id FROM item_snapshot s JOIN content_item c ON c.id = s.content_item_id "
                "WHERE c.external_id = 'vShort1' AND s.reading_date = :d"), {"d": day})).scalar()
            if sid is None:
                continue
            await conn.execute(text("UPDATE item_snapshot SET impressions = :n WHERE id = :s"), {"n": shown, "s": sid})
            await conn.execute(text("UPDATE youtube_item_snapshot SET impressions_ctr = :r WHERE item_snapshot_id = :s"),
                               {"r": rate, "s": sid})
        shown = (await conn.execute(text("SELECT SUM(impressions) FROM item_snapshot"))).scalar()
    page = (await client.get("/videos/vShort1?period=28")).text
    assert shown == 400, "the seed should have views on both days"
    assert "400" in page and "8.0% clicked through" in page
    listing = (await client.get("/videos?period=28")).text
    assert "8.0%" in listing


async def test_the_curator_token_is_checked_against_the_curator_before_it_is_saved(migrated):
    s = web_settings(migrated)
    seed(s)
    engine = make_engine(s)

    def fake_curator(request):
        ok = request.headers.get("authorization") == "Bearer good-curator-token" and request.url.path == "/curator/api/export/ping"  # the hub's curator, under its prefix
        return httpx.Response(200, json={"ok": True}) if ok else httpx.Response(401, text="wrong token")

    app = create_app(s, engine=engine, youtube_transport=httpx.MockTransport(FakeGoogle().handle),
                     posting_transport=httpx.MockTransport(fake_posting), curator_transport=httpx.MockTransport(fake_curator))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await login(client)
            bad = await client.post("/admin/keys/curator", data={"CURATOR_API_TOKEN": "bad"})
            assert "Not saved" in bad.headers["location"].replace("+", " ")
            good = await client.post("/admin/keys/curator", data={"CURATOR_API_TOKEN": "good-curator-token"})
            assert "curator accepted the token" in good.headers["location"].replace("+", " ")
            page = (await client.get("/admin")).text
            assert "Replace the curator token" in page and "Pull Curator now" in page
            assert (await client.post("/admin/pull", data={"source": "curator"})).status_code == 303
            assert await scalar(engine, "SELECT source FROM pull_request") == "curator"
    finally:
        await engine.dispose()
