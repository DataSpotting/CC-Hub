"""Author photos from Wikipedia: only freely licensed images are kept."""

from __future__ import annotations

import io

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image

from hub.posting.services import wikipedia_images
from hub.posting.services.wikipedia_images import NoFreeImage, is_free_licence


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 40), (10, 90, 160)).save(buffer, "JPEG")
    return buffer.getvalue()


def _wikipedia(lead="Ada.jpg", missing=False):
    if missing:
        return {"query": {"pages": [{"title": "Nobody", "missing": True}]}}
    page = {"title": "Ada"}
    if lead:
        page["pageimage"] = lead
        page["original"] = {"source": "https://upload.example/Ada.jpg"}
    return {"query": {"pages": [page]}}


def _commons(licence, mime="image/jpeg", artist="<a href='x'>A. Photographer</a>"):
    meta = {}
    if licence is not None:
        meta["LicenseShortName"] = {"value": licence}
    if artist:
        meta["Artist"] = {"value": artist}
    return {"query": {"pages": [{"imageinfo": [{"extmetadata": meta, "mime": mime}]}]}}


def _client(wiki, commons, body=None, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "en.wikipedia.org":
            return httpx.Response(200, json=wiki)
        if host == "commons.wikimedia.org":
            return httpx.Response(200, json=commons)
        return httpx.Response(status, content=_jpeg() if body is None else body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


@pytest.mark.parametrize(
    "name",
    ["Public domain", "CC0", "CC BY 4.0", "CC BY-SA 3.0", "CC BY-SA 4.0", "PD-old-70"],
)
def test_free_licences_are_accepted(name):
    assert is_free_licence(name)


@pytest.mark.parametrize(
    "name",
    [None, "", "Fair use", "CC BY-NC 4.0", "CC BY-ND 2.0", "CC BY-NC-SA 3.0", "All rights reserved"],
)
def test_non_free_licences_are_refused(name):
    assert not is_free_licence(name)


async def test_a_free_photo_is_downloaded_with_its_credit(tmp_path):
    async with _client(_wikipedia(), _commons("CC BY-SA 4.0")) as client:
        photo = await wikipedia_images.fetch_lead_image(
            client, "Ada", directory=tmp_path / "a", max_bytes=1_000_000
        )
    assert photo.path.is_file() and photo.path.suffix == ".jpg"
    assert photo.license == "CC BY-SA 4.0"
    assert photo.credit == "A. Photographer"  # markup stripped
    assert photo.source_name == "Ada.jpg"


@pytest.mark.parametrize(
    ("wiki", "commons", "fragment"),
    [
        (_wikipedia(missing=True), _commons("CC0"), "no page"),
        (_wikipedia(lead=None), _commons("CC0"), "no lead image"),
        (_wikipedia(), _commons("CC BY-NC 4.0"), "not freely licensed"),
        (_wikipedia(), _commons(None), "no licence listed"),
        (_wikipedia(), _commons("CC0", mime="image/svg+xml"), "not JPEG"),
    ],
)
async def test_nothing_is_kept_when_there_is_no_free_image(tmp_path, wiki, commons, fragment):
    async with _client(wiki, commons) as client:
        with pytest.raises(NoFreeImage, match=fragment):
            await wikipedia_images.fetch_lead_image(
                client, "Ada", directory=tmp_path / "a", max_bytes=1_000_000
            )
    assert not list((tmp_path / "a").glob("*")) if (tmp_path / "a").exists() else True


async def test_an_undecodable_download_is_removed(tmp_path):
    async with _client(_wikipedia(), _commons("CC0"), body=b"this is not an image") as client:
        with pytest.raises(NoFreeImage, match="not a readable image"):
            await wikipedia_images.fetch_lead_image(
                client, "Ada", directory=tmp_path / "a", max_bytes=1_000_000
            )
    assert list((tmp_path / "a").glob("*")) == []


async def test_an_oversized_download_is_removed(tmp_path):
    async with _client(_wikipedia(), _commons("CC0")) as client:
        with pytest.raises(NoFreeImage, match="larger than"):
            await wikipedia_images.fetch_lead_image(
                client, "Ada", directory=tmp_path / "a", max_bytes=10
            )
    assert list((tmp_path / "a").glob("*")) == []


# --- The route ---


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_the_route_stores_the_photo_and_refuses_a_repeat(
    client, session, author, tmp_path, monkeypatch
):
    from sqlalchemy import select

    from hub.posting.models import AuthorImage
    from hub.posting.routes import quotes as quotes_route

    author_id = author.id  # read before any rollback expires the instance
    monkeypatch.setattr(quotes_route.settings, "media_root", tmp_path)
    monkeypatch.setattr(
        wikipedia_images,
        "build_client",
        lambda: _client(_wikipedia(), _commons("CC BY 4.0")),
    )

    first = await client.post(f"/api/authors/{author_id}/wikipedia-image")
    assert first.status_code == 200 and first.json()["license"] == "CC BY 4.0"

    await session.rollback()
    image = (await session.execute(select(AuthorImage))).scalars().one()
    assert image.license == "CC BY 4.0" and image.credit == "A. Photographer"

    again = await client.post(f"/api/authors/{author_id}/wikipedia-image")
    assert again.status_code == 409
    assert len(list((tmp_path / "authors" / str(author_id)).glob("*"))) == 1


async def test_the_route_reports_a_non_free_photo(client, author, tmp_path, monkeypatch):
    from hub.posting.routes import quotes as quotes_route

    monkeypatch.setattr(quotes_route.settings, "media_root", tmp_path)
    monkeypatch.setattr(
        wikipedia_images, "build_client", lambda: _client(_wikipedia(), _commons("Fair use"))
    )
    response = await client.post(f"/api/authors/{author.id}/wikipedia-image")
    assert response.status_code == 422
    assert "not freely licensed" in response.json()["error"]

    missing = await client.post("/api/authors/999999/wikipedia-image")
    assert missing.status_code == 404


# --- import_author_photo ---


async def test_import_author_photo_stores_the_licence_and_credit(
    session, author, tmp_path, monkeypatch
):
    from hub.posting.models import AuthorImage

    monkeypatch.setattr(wikipedia_images.settings, "media_root", tmp_path)

    author_id = author.id
    async with _client(_wikipedia(), _commons("CC BY 4.0")) as client:
        image = await wikipedia_images.import_author_photo(
            session, client, author, max_bytes=1_000_000
        )
    assert image.license == "CC BY 4.0" and image.credit == "A. Photographer"

    await session.rollback()
    rows = (await session.execute(select_images(author_id))).scalars().all()
    assert len(rows) == 1 and isinstance(rows[0], AuthorImage)


def select_images(author_id):
    from sqlalchemy import select

    from hub.posting.models import AuthorImage

    return select(AuthorImage).where(AuthorImage.author_id == author_id)


async def test_a_repeat_import_leaves_no_second_file(session, author, tmp_path, monkeypatch):
    monkeypatch.setattr(wikipedia_images.settings, "media_root", tmp_path)
    author_id = author.id
    async with _client(_wikipedia(), _commons("CC0")) as client:
        await wikipedia_images.import_author_photo(session, client, author, max_bytes=1_000_000)
        await session.refresh(author, ["images"])
        with pytest.raises(wikipedia_images.AlreadyHavePhoto):
            await wikipedia_images.import_author_photo(
                session, client, author, max_bytes=1_000_000
            )
    files = list((tmp_path / "authors" / str(author_id)).glob("*"))
    assert len(files) == 1


async def test_a_non_free_photo_is_not_stored(session, author, tmp_path, monkeypatch):
    monkeypatch.setattr(wikipedia_images.settings, "media_root", tmp_path)
    author_id = author.id
    async with _client(_wikipedia(), _commons("CC BY-NC 4.0")) as client:
        with pytest.raises(NoFreeImage, match="not freely licensed"):
            await wikipedia_images.import_author_photo(
                session, client, author, max_bytes=1_000_000
            )
    await session.rollback()
    assert (await session.execute(select_images(author_id))).scalars().all() == []
