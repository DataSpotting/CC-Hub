"""The photo library: kept on purpose, stored once, picked as an ordinary upload."""

from __future__ import annotations

import io
from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import LibraryPhoto, ScheduledPost
from hub.posting.services import library, settings_service
from hub.posting.timeutils import format_local_input, utcnow


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


@pytest.fixture(autouse=True)
def no_scheduler(monkeypatch):
    from hub.posting.services.scheduler_service import scheduler_service

    monkeypatch.setattr(scheduler_service, "register", lambda *a, **k: None)
    monkeypatch.setattr(scheduler_service, "unregister", lambda *a, **k: None)


@pytest_asyncio.fixture
async def app_main(engine, monkeypatch):
    from hub.posting import main, security

    async def noop():
        return None

    monkeypatch.setattr(main.scheduler_service, "start", noop)
    monkeypatch.setattr(main.scheduler_service, "stop", noop)
    monkeypatch.setattr(main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    return main


def _client(app_main) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False)


@pytest_asyncio.fixture
async def client(app_main):
    async with _client(app_main) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def _png(colour=(200, 30, 30), size=(3000, 1500), mode="RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, colour).save(buffer, "PNG")
    return buffer.getvalue()


def _file(name="beach.png", data=None, field="photos"):
    return (field, (name, data or _png(), "image/png"))


async def _photos(session) -> list[LibraryPhoto]:
    await session.rollback()
    return list((await session.execute(select(LibraryPhoto).order_by(LibraryPhoto.id))).scalars())


def _later() -> str:
    return format_local_input(utcnow() + timedelta(days=2))


# --- Keeping a photo ------------------------------------------------------------


async def test_a_photo_is_kept_as_a_small_jpeg_once(session, media):
    source = media / "big.png"
    source.write_bytes(_png(mode="RGBA", colour=(10, 20, 30, 0)))

    first = await library.keep(session, source, "Big")
    assert first.added
    stored = library.path_for(first.photo)
    assert stored.parent == media / "library" and stored.suffix == ".jpg"
    with Image.open(stored) as image:
        assert image.format == "JPEG" and max(image.size) == 2048
        assert image.getpixel((5, 5)) == (255, 255, 255), "transparency is laid on white"
    assert (first.photo.width, first.photo.height) == (2048, 1024)

    again = await library.keep(session, source, "Big again")
    assert not again.added and again.photo.id == first.photo.id
    # A photo picked from the library comes back as the library's own bytes.
    picked = media / "picked.jpg"
    picked.write_bytes(stored.read_bytes())
    assert (await library.keep(session, picked, "Picked")).photo.id == first.photo.id
    assert len(list((media / "library").glob("*.jpg"))) == 1


async def test_an_unreadable_photo_or_a_full_library_is_refused(session, media, monkeypatch):
    bad = media / "bad.png"
    bad.write_bytes(b"not a picture")
    with pytest.raises(library.LibraryError, match="not a readable image"):
        await library.keep(session, bad, "Bad")

    good = media / "good.png"
    good.write_bytes(_png(size=(50, 50)))
    monkeypatch.setattr(library, "MAX_PHOTOS", 0)
    with pytest.raises(library.LibraryError, match="full"):
        await library.keep(session, good, "Good")
    assert list((media / "library").glob("*")) == []


async def test_search_matches_every_word_and_typed_wildcards_are_literal(session, media):
    for i, name in enumerate(["Beach sunset", "Sunset over hills", "100% cotton", "Office"]):
        path = media / f"{i}.png"
        path.write_bytes(_png(colour=(i * 40, 10, 10), size=(40, 40)))
        await library.keep(session, path, name)

    names = lambda photos: sorted(p.name for p in photos)  # noqa: E731
    assert names((await library.search(session, "sunset"))[0]) == ["Beach sunset", "Sunset over hills"]
    assert names((await library.search(session, "hills SUNSET"))[0]) == ["Sunset over hills"]
    assert names((await library.search(session, "100%"))[0]) == ["100% cotton"]
    assert (await library.search(session, "%"))[1] == 1
    assert (await library.search(session, ""))[1] == 4


async def test_a_photo_just_used_comes_first(session, media):
    ids = []
    for i in range(3):
        path = media / f"{i}.png"
        path.write_bytes(_png(colour=(10, i * 60, 10), size=(40, 40)))
        photo = (await library.keep(session, path, f"Photo {i}")).photo
        # Hours apart: the column keeps whole seconds.
        photo.created_at = utcnow() - timedelta(hours=10 - i)
        ids.append(photo.id)
    await session.commit()
    photos, _ = await library.search(session)
    assert [p.id for p in photos] == ids[::-1], "newest first"
    await library.mark_used(session, ids[0])
    photos, _ = await library.search(session)
    assert photos[0].id == ids[0]


# --- The page and the API -------------------------------------------------------


async def test_the_page_adds_renames_and_deletes(client, session, media):
    response = await client.post(
        "/library/upload",
        files=[_file("Summer_beach.png"), _file("nope.png", b"text", "photos"), _file("again.png")],
    )
    location = response.headers["location"]
    assert "1+photo+added" in location and "already+in+the+library" in location
    assert "not+a+readable+image" in location

    (photo,) = await _photos(session)
    assert photo.name == "Summer beach"
    html = (await client.get("/library")).text
    assert "Summer beach" in html and f"/media/library/{photo.file_name}" in html

    await client.post(f"/library/{photo.id}/rename", data={"name": "  The   beach  "})
    (photo,) = await _photos(session)
    assert photo.name == "The beach"

    served = await client.get(f"/media/library/{photo.file_name}")
    assert served.status_code == 200 and served.headers["content-type"] == "image/jpeg"

    photo_id = photo.id
    await client.post(f"/library/{photo_id}/delete")
    assert await _photos(session) == []
    assert list((media / "library").glob("*.jpg")) == []
    assert "no+longer" in (await client.post(f"/library/{photo_id}/delete")).headers["location"]


async def test_the_api_lists_and_keeps_for_the_pickers(client, session):
    response = await client.post("/api/library", files=[_file()], data={"name": "Drake"})
    assert response.status_code == 201
    (kept,) = response.json()["photos"]
    assert kept["name"] == "Drake" and kept["url"].startswith("/media/library/")

    listing = (await client.get("/api/library", params={"q": "drake"})).json()
    assert listing["total"] == 1 and listing["photos"][0]["id"] == kept["id"]
    assert (await client.post(f"/api/library/{kept['id']}/used")).json()["ok"]
    assert (await client.post("/api/library/999999/used")).status_code == 404
    bad = await client.post("/api/library", files=[_file("x.png", b"nope")])
    assert bad.status_code == 400


async def test_the_library_needs_the_login(app_main, session, media):
    path = media / "a.png"
    path.write_bytes(_png(size=(30, 30)))
    photo = (await library.keep(session, path, "A")).photo
    async with _client(app_main) as anonymous:
        headers = {"Accept": "application/json"}
        for url in ("/api/library", f"/media/library/{photo.file_name}"):
            assert (await anonymous.get(url, headers=headers)).status_code == 401, url
        assert (await anonymous.post("/api/library", headers=headers, files=[_file()])).status_code == 401
        page = await anonymous.get("/library", headers={"Accept": "text/html"})
        assert page.status_code in (302, 303, 307) and "/login" in page.headers["location"]


async def test_only_a_stored_photo_name_is_served(client, media):
    incoming = media / "library" / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    (incoming / ("a" * 32 + ".jpg")).write_bytes(b"x")
    for path in ("incoming/" + "a" * 32 + ".jpg", "../.env", "b" * 32 + ".jpg"):
        assert (await client.get("/media/library/" + path)).status_code == 404, path


# --- Keeping a post's photos ----------------------------------------------------


def _compose(**extra):
    return {
        "content_type": "custom_text", "platforms": "bluesky",
        "scheduled_time": _later(), "custom_text": "With a photo", **extra,
    }


async def test_compose_keeps_photos_only_when_ticked(client, session, media):
    await client.post("/compose", data=_compose(), files=[_file("one.png", field="images")])
    assert await _photos(session) == []

    response = await client.post(
        "/compose", data=_compose(keep_in_library="on"),
        files=[_file("Two_photo.png", _png(colour=(1, 2, 3)), "images")],
    )
    assert "kept+in+the+library" in response.headers["location"]
    (photo,) = await _photos(session)
    assert photo.name == "Two photo"

    posts = (await session.execute(select(ScheduledPost).order_by(ScheduledPost.id))).scalars().all()
    (own,) = posts[-1].options["image_paths"]
    assert Path(own).parent == media / "uploads", "the post keeps its own copy, never the library's"
    assert "kept in the library" in (await client.get(response.headers["location"])).text

    again = await client.post(
        "/compose", data=_compose(keep_in_library="on"),
        files=[_file("Two_photo.png", _png(colour=(1, 2, 3)), "images")],
    )
    assert "Already+in+the+library" in again.headers["location"]
    assert len(await _photos(session)) == 1


async def test_an_edit_keeps_only_its_new_photos(client, session, media):
    post = ScheduledPost(
        content_type="custom_text", custom_text="Words", platforms={"bluesky": {}},
        scheduled_time=utcnow() + timedelta(days=1), status="pending",
    )
    session.add(post)
    await session.commit()
    response = await client.post(
        f"/posts/{post.id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "Words", "keep_in_library": "on"},
        files=[_file("added.png", field="images")],
    )
    assert "kept+in+the+library" in response.headers["location"]
    assert [p.name for p in await _photos(session)] == ["added"]


# --- The meme templates from before ---------------------------------------------


async def test_old_meme_templates_move_into_the_library_once(session, media):
    old = media / "memes"
    old.mkdir()
    (old / ("a" * 32 + ".png")).write_bytes(_png(colour=(9, 9, 9), size=(60, 40)))
    await settings_service._write(session, library.OLD_MEME_KEY, {"templates": [
        {"id": "1" * 32, "name": "Drake", "file": "a" * 32 + ".png"},
        {"id": "2" * 32, "name": "Escapes", "file": "../../secret.png"},
        {"id": "3" * 32, "name": "Gone", "file": "c" * 32 + ".png"},
    ]})

    assert await library.absorb_meme_templates(session) == 1
    assert [p.name for p in await _photos(session)] == ["Drake"]
    assert await settings_service._read(session, library.OLD_MEME_KEY) is None
    assert not old.exists()
    assert await library.absorb_meme_templates(session) == 0


# --- Where the pickers are ------------------------------------------------------


async def test_the_pickers_are_on_compose_and_the_meme_maker(client):
    html = (await client.get("/compose")).text
    for needle in ('id="library-picker"', 'id="from-library"', 'name="keep_in_library"',
                   "js/library_picker.js", 'id="meme-maker"', 'id="mm-lib-search"'):
        assert needle in html, needle
    script = (Path(__file__).resolve().parents[2] / "hub" / "posting" / "static" / "js" / "meme_maker.js").read_text()
    assert "/api/memes/templates" not in script and "/api/library" in script
