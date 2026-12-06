"""HTTP-level behaviour: the auth gate on every route.

Exercised through the real ASGI app so the dependency wiring is covered, not
just the helper functions.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

PAGES = [
    "/",
    "/compose",
    "/posts",
    "/posts/calendar",
    "/posts/1/edit",
    "/posts/1/duplicate",
    "/quotes",
    "/authors",
    "/automation",
    "/settings",
]
API_ENDPOINTS = [
    ("POST", "/api/posts/1/cancel"),
    ("POST", "/api/posts/1/retry"),
    ("POST", "/api/posts/1/delete"),
    ("POST", "/api/posts/1/check"),
    ("POST", "/api/posts/bulk"),
    ("POST", "/api/posts/1/finish-thread"),
    ("POST", "/api/quotes/1/delete"),
    ("POST", "/api/quotes/1/reset-cooldown"),
    ("POST", "/api/authors/1/delete"),
    ("POST", "/api/author-images/1/delete"),
    ("POST", "/api/credentials/bluesky/test"),
    ("POST", "/api/recurring/1/stop"),
    ("POST", "/automation/new"),
    ("POST", "/api/automation/preview"),
    ("POST", "/quotes/import"),
    ("GET", "/api/scheduler/status"),
]


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    """The real app, with the scheduler stubbed out.

    Starting a real scheduler here would register jobs against whatever is in
    the test database and fire them mid-test.
    """
    from hub.posting import main as app_main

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
    from hub.posting import security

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
    from hub.posting import security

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
    from hub.posting.routes import media

    monkeypatch.setattr(media.settings, "media_root", tmp_path)
    generated = tmp_path / "generated"
    generated.mkdir(parents=True)
    (generated / "card.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    response = await client.get("/media/generated/card.png")
    assert response.status_code == 200


async def test_author_photos_are_not_public(client, tmp_path, monkeypatch):
    from hub.posting.routes import media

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


async def test_cancelling_the_managed_head_turns_the_schedule_off(
    client, session, monkeypatch
):
    """Cancelling just the row would leave the saved configuration saying
    "enabled" while the page showed "Off" -- and startup reconciliation would
    then quietly start it again."""
    from hub.posting import security
    from hub.posting.models import QuoteSchedule
    from hub.posting.services import automation_service
    from hub.posting.services.settings_service import QuoteAutomation

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    await client.post("/login", data={"password": "test-pw", "next": "/"})

    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule = await automation_service.save(session, config)
    head = await automation_service.apply(session, schedule)
    schedule_id = schedule.id

    response = await client.post(
        f"/api/posts/{head.id}/cancel", headers={"Accept": "application/json"}
    )
    assert response.status_code == 200
    assert response.json()["automation_disabled"] is True

    await session.rollback()
    assert (await session.get(QuoteSchedule, schedule_id)).enabled is False
    assert await automation_service.find_managed_series(session, schedule_id) is None


async def test_cancelling_an_ordinary_post_leaves_the_schedule_alone(
    client, session, monkeypatch
):
    from hub.posting import security
    from hub.posting.models import QuoteSchedule, ScheduledPost
    from hub.posting.services import automation_service
    from hub.posting.services.settings_service import QuoteAutomation
    from hub.posting.timeutils import utcnow

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    await client.post("/login", data={"password": "test-pw", "next": "/"})

    config = QuoteAutomation(enabled=True, platforms={"bluesky": {}})
    schedule = await automation_service.save(session, config)
    await automation_service.apply(session, schedule)
    schedule_id = schedule.id

    one_off = ScheduledPost(
        source="manual",
        content_type="custom_text",
        custom_text="Just this one.",
        custom_headline="Title",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        status="pending",
        cooldown_days=180,
    )
    session.add(one_off)
    await session.commit()
    await session.refresh(one_off)

    response = await client.post(
        f"/api/posts/{one_off.id}/cancel", headers={"Accept": "application/json"}
    )
    assert response.status_code == 200
    assert "automation_disabled" not in response.json()

    await session.rollback()
    assert (await session.get(QuoteSchedule, schedule_id)).enabled is True
    assert await automation_service.find_managed_series(session, schedule_id) is not None


def message_of(response) -> str:
    """The ?message= a redirect carries, decoded the way a browser would."""
    query = urlsplit(response.headers["location"]).query
    return parse_qs(query).get("message", [""])[0]


async def test_a_csv_upload_imports_through_the_real_app(client, session, monkeypatch):
    """The service is covered directly; this checks the wiring -- multipart
    upload, the preview checkbox, and what comes back on the page."""
    from sqlalchemy import func, select

    from hub.posting import security
    from hub.posting.models import Quote

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    await client.post("/login", data={"password": "test-pw", "next": "/"})

    csv = b"quote,author,source\nA quote worth keeping.,Someone,A Book\n"

    dry = await client.post(
        "/quotes/import",
        files={"file": ("quotes.csv", csv, "text/csv")},
        data={"preview": "on"},
    )
    assert dry.status_code == 303
    assert "Preview only" in message_of(dry)

    await session.rollback()
    assert (
        await session.execute(select(func.count()).select_from(Quote))
    ).scalar_one() == 0

    wet = await client.post(
        "/quotes/import", files={"file": ("quotes.csv", csv, "text/csv")}
    )
    assert wet.status_code == 303

    await session.rollback()
    stored = (await session.execute(select(Quote))).scalars().all()
    assert len(stored) == 1
    assert stored[0].source == "A Book"


async def test_a_csv_the_importer_cannot_read_says_why(client, monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    await client.post("/login", data={"password": "test-pw", "next": "/"})

    response = await client.post(
        "/quotes/import",
        files={"file": ("wrong.csv", b"colour,shape\nred,round\n", "text/csv")},
    )
    assert response.status_code == 303
    location = message_of(response)
    # Names both what is missing and what the file actually had.
    assert "author" in location and "colour" in location


# --- malformed form input ---
#
# Every one of these reached the database and came back as a 500. The compose
# form already guarded cooldown_days this way; the fields beside it did not.


@pytest_asyncio.fixture
async def logged_in(client, monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("pw")
    )
    await client.post("/login", data={"password": "pw", "next": "/"})
    return client


COMPOSE = {
    "platforms": "bluesky",
    "content_type": "custom_text",
    "custom_text": "hi",
    "scheduled_time": "2027-01-01T09:00",
}


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("author_id is not a number", {"content_type": "quote", "author_id": "abc"}),
        ("quote_id is not a number", {"content_type": "quote", "quote_id": "x"}),
        ("content_type is not in the enum", {"content_type": "banana"}),
    ],
)
async def test_bad_compose_input_is_reported_not_a_500(logged_in, label, overrides):
    response = await logged_in.post("/compose", data={**COMPOSE, **overrides})
    assert response.status_code == 303, label
    assert "/compose?error=" in response.headers["location"], label


async def test_a_bad_author_filter_does_not_500_the_automation_page(logged_in):
    response = await logged_in.post(
        "/automation/new",
        data={
            "name": "Test",
            "enabled": "on",
            "frequency": "daily",
            "slots": "09:00",
            "platforms": "bluesky",
            "content_type": "quote",
            "author_ids": ["abc", "../1"],
            "author_fields": "Nonsense",
        },
    )
    # Junk ids are dropped; an unknown field is refused with the form shown again.
    assert response.status_code == 400
    assert "Unknown field" in response.text


async def test_a_posted_post_cannot_be_stopped_as_if_it_were_a_series(
    logged_in, session
):
    """Any post id would do, so a stale button could erase real history."""
    from hub.posting.models import ScheduledPost
    from hub.posting.timeutils import utcnow

    post = ScheduledPost(
        source="manual",
        content_type="custom_text",
        custom_text="already sent",
        platforms={"bluesky": {}},
        scheduled_time=utcnow(),
        status="posted",
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)

    response = await logged_in.post(f"/api/recurring/{post.id}/stop")

    assert response.status_code == 400
    await session.rollback()
    await session.refresh(post)
    assert post.status == "posted", "a delivered post was cancelled"


# --- values assembled into HTML in the browser ---
#
# The preview tables are built with string concatenation and assigned to
# innerHTML, so Jinja's autoescaping never sees them. Quote text and author
# names are operator-supplied, and the Quotes page is bulk-paste-from-anywhere
# by design. There is no JS test runner here, so this reads the templates.

INTERPOLATED = {
    "templates/automation_edit.html": [
        "data.error", "data.summary", "data.posts_per_month", "data.days_of_runway",
        "data.pool.available", "data.pool.total", "row.quote", "row.author",
        "row.note", "when", "data.window", "data.pool.authors", "data.clash",
    ],
    "templates/quotes.html": ["data.error", "data.url"],
}


@pytest.mark.parametrize("template", sorted(INTERPOLATED))
def test_browser_built_html_escapes_every_value(template):
    from pathlib import Path

    from hub.posting.config import PACKAGE_DIR

    source = Path(PACKAGE_DIR, template).read_text()
    assert "function esc(" in source, f"{template} has no escaper"

    for line in source.splitlines():
        if "innerHTML" not in line or "return box.innerHTML" in line:
            continue
        for name in INTERPOLATED[template]:
            if f"+ {name}" in line or f"({name}" in line:
                assert f"esc({name}" in line, (
                    f"{template}: {name} reaches innerHTML unescaped:\n    {line.strip()}"
                )


async def test_quote_text_is_returned_as_data_not_markup(logged_in, session):
    """The API is right to return the text raw; the page must escape it."""
    from hub.posting.models import Author, Quote

    author = Author(name="Anon")
    session.add(author)
    await session.commit()
    session.add(
        Quote(text="A saying. <img src=x onerror=alert(1)>", author_id=author.id,
              status="active")
    )
    await session.commit()

    response = await logged_in.post(
        "/api/automation/preview",
        data={"slots": "09:00", "frequency": "daily", "content_type": "quote",
              "platforms": "bluesky", "count": "1"},
    )
    assert response.status_code == 200
    assert "<img src=x" in response.json()["rows"][0]["quote"]


# --- login throttling, through the route ---


async def test_repeated_wrong_passwords_lock_the_client_out(client, monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("pw")
    )
    monkeypatch.setattr(security.settings, "login_max_attempts", 3)

    for _ in range(3):
        rejected = await client.post("/login", data={"password": "wrong"})
        assert rejected.status_code == 401

    locked = await client.post("/login", data={"password": "wrong"})
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0

    # And the lockout is not bypassed by knowing the password.
    with_correct = await client.post("/login", data={"password": "pw"})
    assert with_correct.status_code == 429


async def test_a_successful_login_resets_the_count(client, monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("pw")
    )
    monkeypatch.setattr(security.settings, "login_max_attempts", 3)

    for _ in range(2):
        await client.post("/login", data={"password": "wrong"})

    good = await client.post("/login", data={"password": "pw"})
    assert good.status_code == 303

    # Back to a full budget: two more failures must not lock.
    for _ in range(2):
        again = await client.post("/login", data={"password": "wrong"})
        assert again.status_code == 401


# --- messages survive the redirect that carries them ---


async def test_a_message_with_url_punctuation_arrives_intact(logged_in):
    """These carry user input. Raw, a # truncates it and an & splits it."""
    from urllib.parse import parse_qs, urlparse

    name = "Ruth B&B #1 = 100% sure?"
    response = await logged_in.post(
        "/quotes/add", data={"text": "A quote.", "author_name": name, "bulk": ""}
    )

    assert response.status_code == 303
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert list(query) == ["message"], f"extra parameters injected: {list(query)}"
    assert name in query["message"][0]


async def test_the_retry_button_does_not_call_a_cancelled_post_a_retry(logged_in):
    """A cancelled post was never sent, so "Retry" is the wrong question.

    The route accepts 'cancelled' on purpose -- the button doubles as "send it
    after all" -- but one click with a dialog about retrying failures sends
    something the operator deliberately stopped.
    """
    from pathlib import Path

    from hub.posting.config import PACKAGE_DIR

    source = Path(PACKAGE_DIR, "templates/dashboard.html").read_text()

    assert "data-status=" in source, "the button cannot tell cancelled from failed"
    assert "Send anyway" in source
    assert "You cancelled this post" in source

    retry_block = source[source.index("[data-retry]") :]
    assert "cancelled" in retry_block[:600], "the confirm text does not branch"


async def test_saving_a_new_token_restarts_the_renewal_clock(client, session, monkeypatch):
    """A new token has its own age. Keeping the old one's history would mean
    renewing on the wrong schedule, and a stale failure would keep warning."""
    from sqlalchemy import select

    from hub.posting import security
    from hub.posting.models import ApiCredential
    from hub.posting.services import token_refresh

    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    await client.post("/login", data={"password": "test-pw", "next": "/"})

    session.add(
        ApiCredential(
            platform="threads",
            other_config={
                token_refresh.REFRESHED_AT: "2026-01-01T00:00:00",
                token_refresh.REFRESH_ERROR: "expired",
            },
            is_active=True,
        )
    )
    await session.commit()

    await client.post("/settings/threads", data={"access_token": "brand-new"})

    await session.rollback()
    row = (
        await session.execute(select(ApiCredential).where(ApiCredential.platform == "threads"))
    ).scalar_one()
    assert token_refresh.REFRESHED_AT not in row.other_config
    assert token_refresh.REFRESH_ERROR not in row.other_config
