"""Odd input gets a clear answer and leaves nothing behind -- never a 500.

Each case here was a 500 (or a stray file) before: a superscript digit that
passes ``isdigit()``, ``inf`` in a number box, year 9999, a quote deleted while
Compose was open, a title the column cannot hold.
"""

from __future__ import annotations

import io

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select

from hub.posting import form_values
from hub.posting.config import settings
from hub.posting.models import ScheduledPost
from hub.posting.timeutils import utcnow


@pytest_asyncio.fixture
async def client(engine, monkeypatch, tmp_path):
    from hub.posting import main as app_main

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(settings, "media_root", tmp_path)
    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


@pytest_asyncio.fixture
async def logged_in(client, monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("pw"))
    await client.post("/login", data={"password": "pw", "next": "/"})
    return client


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 40), (10, 120, 200)).save(buffer, "PNG")
    return buffer.getvalue()


async def _posts(session) -> int:
    await session.rollback()
    return (await session.execute(select(func.count()).select_from(ScheduledPost))).scalar_one()


# --- the parsers themselves -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("12", 12), (" 7 ", 7), ("²", None), ("١٢", None), ("-3", None), ("1e3", None),
     ("99999999999", None), ("", None), (None, None)],
)
def test_digits_takes_ascii_whole_numbers_only(raw, expected):
    assert form_values.digits(raw) == expected


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "1e400"])
def test_finite_refuses_what_round_cannot_take(raw):
    with pytest.raises(ValueError):
        form_values.finite(raw)


@pytest.mark.parametrize(("raw", "ok"), [("2026-10-12", True), ("9999-12-31", False), ("0001-01-01", False)])
def test_day_keeps_to_years_the_app_uses(raw, ok):
    assert (form_values.day(raw) is not None) is ok


# --- Compose refuses before it stores ------------------------------------------------


COMPOSE = {"platforms": "bluesky", "content_type": "custom_text", "scheduled_time": "2030-01-01T09:00"}


async def test_a_quote_deleted_while_compose_was_open_is_a_message(logged_in, session, tmp_path):
    response = await logged_in.post(
        "/compose",
        data={**COMPOSE, "content_type": "quote", "quote_id": "987654"},
        files={"images": ("p.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert response.status_code == 303 and "error=" in response.headers["location"]
    assert await _posts(session) == 0
    assert not list(settings.uploads_dir.glob("*.png")), "the photo was left behind"


async def test_a_title_longer_than_the_column_is_a_message(logged_in, session):
    response = await logged_in.post(
        "/compose",
        data={**COMPOSE, "custom_text": "hi", "custom_headline": "x" * 281},
        files={"images": ("p.png", _png(), "image/png")},
        follow_redirects=False,
    )
    assert response.status_code == 303 and "error=" in response.headers["location"]
    assert await _posts(session) == 0
    assert not list(settings.uploads_dir.glob("*.png"))


@pytest.mark.parametrize(("typed", "stored"), [("²", None), ("99999999999", None), ("50000", 3650), ("30", 30)])
async def test_a_cooldown_is_read_within_bounds(logged_in, session, typed, stored):
    response = await logged_in.post(
        "/compose", data={**COMPOSE, "custom_text": "hi", "cooldown_days": typed}, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    await session.rollback()
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    if stored is None:
        assert 0 <= post.cooldown_days <= 3650  # the default
    else:
        assert post.cooldown_days == stored


# --- numbers and dates that used to be a 500 ---------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/quotes?last_days=99999999999",
        "/quotes?last_days=9999999",
        "/quotes?posted_to=9999-12-31",
        "/quotes?posted_from=0001-01-01",
        "/quotes?author_id=%C2%B2",
        "/posts/calendar?month=9999-12",
        "/posts/calendar?month=1-01",
        "/results?schedule=%C2%B2",
    ],
)
async def test_odd_query_strings_are_not_a_500(logged_in, path):
    response = await logged_in.get(path, headers={"Accept": "text/html"})
    assert response.status_code == 200, (path, response.status_code)


async def test_infinity_in_a_photo_crop_is_a_400(logged_in, session):
    from hub.posting.models import Author, AuthorImage

    author = Author(name="Somebody")
    session.add(author)
    await session.flush()
    image = AuthorImage(author_id=author.id, image_path="/nowhere.jpg")
    session.add(image)
    await session.commit()

    response = await logged_in.post(
        f"/api/author-images/{image.id}/focus", data={"focus_x": "inf", "focus_y": "50"}
    )
    assert response.status_code == 400


@pytest.mark.parametrize("field", ["card_focus_x", "card_strength"])
async def test_infinity_in_a_card_style_is_a_message(logged_in, session, field):
    response = await logged_in.post(
        "/compose",
        data={**COMPOSE, "content_type": "quote_image", field: "inf", "card_adjust_crop": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert await _posts(session) == 0


async def test_a_bulk_move_of_a_thousand_years_is_a_400(logged_in, session):
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="x", platforms={"bluesky": {}},
        scheduled_time=utcnow(), status="pending", cooldown_days=1,
    )
    session.add(post)
    await session.commit()
    response = await logged_in.post(
        "/api/posts/bulk",
        data={"action": "shift", "ids": str(post.id), "amount": str(10**15), "unit": "minutes"},
    )
    assert response.status_code == 400


async def test_a_superscript_schedule_id_is_ignored_not_a_500(logged_in):
    response = await logged_in.post(
        "/api/automation/preview", data={"schedule_id": "²", "author_ids": "²", "slots": "09:00"}
    )
    assert response.status_code in (200, 400)


# --- what is behind the login now ------------------------------------------------------------


async def test_the_api_docs_need_the_login(client):
    assert (await client.get("/openapi.json")).status_code == 401
    docs = await client.get("/api/docs", headers={"Accept": "text/html"})
    assert docs.status_code == 401


async def test_the_api_docs_are_there_when_logged_in(logged_in):
    assert (await logged_in.get("/api/docs")).status_code == 200
    schema = (await logged_in.get("/openapi.json")).json()
    assert "/compose" in schema["paths"]


async def test_another_site_cannot_log_you_out(client):
    response = await client.post("/logout", follow_redirects=False)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers


async def test_logging_out_still_works(logged_in):
    response = await logged_in.post("/logout", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
