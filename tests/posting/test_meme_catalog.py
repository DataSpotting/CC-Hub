"""Browsing Imgflip and Memegen templates without storing them."""

from __future__ import annotations

import io
import json

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image

from hub.posting.services import meme_catalog


def _jpeg() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (60, 40), (10, 200, 10)).save(buffer, "JPEG")
    return buffer.getvalue()


IMGFLIP = {"success": True, "data": {"memes": [
    {"id": "181913649", "name": "Drake Hotline Bling", "url": "https://i.imgflip.com/30b1gx.jpg", "box_count": 2},
    {"id": "112126428", "name": "Distracted Boyfriend", "url": "https://i.imgflip.com/1ur9b0.jpg", "box_count": 3},
    {"id": "666", "name": "Somewhere else", "url": "https://evil.example/x.jpg", "box_count": 2},
    {"id": "../../x", "name": "Bad id", "url": "https://i.imgflip.com/a.jpg"},
    "not a dict",
]}}
MEMEGEN = [
    {"id": "fine", "name": "This Is Fine", "lines": 2, "blank": "https://api.memegen.link/images/fine.png",
     "keywords": ["dog", "fire"]},
    {"id": "nope", "name": "Plain http", "lines": 2, "blank": "http://api.memegen.link/images/nope.png"},
]


class FakeSites:
    """Both sites, as a MockTransport; flip `down` or point a picture elsewhere."""

    def __init__(self):
        self.down: set[str] = set()
        self.requests: list[str] = []
        self.pictures: dict[str, httpx.Response] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if url == meme_catalog.IMGFLIP_LIST:
            return httpx.Response(503) if "imgflip" in self.down else httpx.Response(200, json=IMGFLIP)
        if url == meme_catalog.MEMEGEN_LIST:
            return httpx.Response(503) if "memegen" in self.down else httpx.Response(200, json=MEMEGEN)
        if url in self.pictures:
            return self.pictures[url]
        if url.startswith(("https://i.imgflip.com/", "https://api.memegen.link/images/")):
            return httpx.Response(200, content=_jpeg(), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)


@pytest.fixture
def sites(monkeypatch):
    fake = FakeSites()
    monkeypatch.setattr(
        meme_catalog,
        "build_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), follow_redirects=False),
    )
    monkeypatch.setattr(meme_catalog, "_cache", meme_catalog._Cache())
    return fake


async def test_both_lists_are_merged_and_bad_entries_skipped(sites):
    cache = await meme_catalog.catalog()
    assert sorted(cache.templates) == ["imgflip:112126428", "imgflip:181913649", "memegen:fine"]
    assert cache.templates["imgflip:112126428"].boxes == 3
    assert cache.errors == {}


async def test_the_list_is_kept_in_memory_until_it_goes_stale(sites):
    await meme_catalog.catalog(now=1000.0)
    await meme_catalog.catalog(now=1000.0 + 60)
    assert sites.requests.count(meme_catalog.IMGFLIP_LIST) == 1
    await meme_catalog.catalog(now=1000.0 + meme_catalog.CATALOG_TTL + 1)
    assert sites.requests.count(meme_catalog.IMGFLIP_LIST) == 2


async def test_one_site_down_leaves_the_other_and_says_so(sites):
    sites.down.add("imgflip")
    cache = await meme_catalog.catalog()
    assert list(cache.templates) == ["memegen:fine"]
    assert cache.errors == {"imgflip": "imgflip could not be reached"}


def test_search_matches_every_word_in_name_or_keywords():
    templates = meme_catalog.parse_imgflip(IMGFLIP) + meme_catalog.parse_memegen(MEMEGEN)
    assert [t.id for t in meme_catalog.search(templates, "boyfriend")] == ["112126428"]
    assert [t.id for t in meme_catalog.search(templates, "dog fire")] == ["fine"]
    assert meme_catalog.search(templates, "drake nothing") == []
    assert len(meme_catalog.search(templates, "  ")) == 3


async def test_a_template_picture_is_fetched_and_checked(sites):
    await meme_catalog.catalog()
    template = await meme_catalog.lookup("imgflip", "181913649")
    data, media_type = await meme_catalog.fetch_picture(template)
    assert media_type == "image/jpeg" and data[:2] == b"\xff\xd8"


async def test_a_redirect_off_the_two_sites_is_never_followed(sites):
    await meme_catalog.catalog()
    template = await meme_catalog.lookup("imgflip", "181913649")
    sites.pictures[template.url] = httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
    with pytest.raises(meme_catalog.TemplateUnavailable):
        await meme_catalog.fetch_picture(template)
    assert not any("169.254" in url for url in sites.requests)


async def test_a_redirect_within_the_site_is_followed(sites):
    await meme_catalog.catalog()
    template = await meme_catalog.lookup("memegen", "fine")
    sites.pictures[template.url] = httpx.Response(301, headers={"location": "/images/fine-v2.png"})
    _data, media_type = await meme_catalog.fetch_picture(template)
    assert media_type == "image/jpeg"
    assert "https://api.memegen.link/images/fine-v2.png" in sites.requests


async def test_something_that_is_not_a_picture_is_refused(sites, monkeypatch):
    await meme_catalog.catalog()
    template = await meme_catalog.lookup("imgflip", "181913649")
    sites.pictures[template.url] = httpx.Response(200, content=b"<html>hi</html>")
    with pytest.raises(meme_catalog.TemplateUnavailable):
        await meme_catalog.fetch_picture(template)
    sites.pictures[template.url] = httpx.Response(200, content=b"x" * 2000)
    monkeypatch.setattr(meme_catalog, "MAX_IMAGE_BYTES", 1000)
    with pytest.raises(meme_catalog.TemplateUnavailable, match="too large"):
        await meme_catalog.fetch_picture(template)


async def test_lookup_refuses_unknown_sources_and_bad_ids(sites):
    assert await meme_catalog.lookup("imgur", "abc") is None
    assert await meme_catalog.lookup("imgflip", "../../etc/passwd") is None
    assert await meme_catalog.lookup("imgflip", "999") is None


# --- The routes -----------------------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch, sites):
    from hub.posting import main, security

    async def noop():
        return None

    monkeypatch.setattr(main.scheduler_service, "start", noop)
    monkeypatch.setattr(main.scheduler_service, "stop", noop)
    monkeypatch.setattr(main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    transport = ASGITransport(app=main.app)
    async with AsyncClient(transport=transport, base_url="http://testserver", follow_redirects=False) as c:
        yield c


async def test_the_catalog_needs_the_login(client):
    for path in ("/api/memes/catalog", "/api/memes/catalog/imgflip/181913649/image"):
        assert (await client.get(path, headers={"Accept": "application/json"})).status_code == 401


async def test_browsing_and_fetching_through_the_routes(client):
    await client.post("/login", data={"password": "test-pw", "next": "/"})
    listing = (await client.get("/api/memes/catalog", params={"q": "boyfriend"})).json()
    (only,) = listing["templates"]
    assert only["boxes"] == 3 and only["thumb"].startswith("https://i.imgflip.com/")
    assert "url" not in only, "the server-side link is not handed out as something to fetch"

    picture = await client.get(only["image"])
    assert picture.status_code == 200
    assert picture.headers["content-type"] == "image/jpeg"
    assert "no-store" not in picture.headers.get("cache-control", "")
    assert json.dumps(listing)  # plain JSON, no surprises

    assert (await client.get("/api/memes/catalog/imgflip/123/image")).status_code == 404
