"""GIFs: searching GIPHY, and sending an animated GIF as it is."""

from __future__ import annotations

import io
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import ScheduledPost
from hub.posting.services import (
    content_builder,
    gif_catalog,
    image_service,
    posting_service,
)
from hub.posting.services.platforms.base import PostContent, PostResult
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.timeutils import format_local_input, utcnow


def _gif_bytes(frames=3, size=(30, 30)) -> bytes:
    shots = [Image.new("RGB", size, (i * 80, 20, 200 - i * 60)) for i in range(frames)]
    buffer = io.BytesIO()
    shots[0].save(buffer, "GIF", save_all=True, append_images=shots[1:], duration=80, loop=0)
    return buffer.getvalue()


def _entry(gif_id="abc123", host="media2.giphy.com", size="2000"):
    def rendition(name):
        return {"url": f"https://{host}/media/{gif_id}/{name}.gif", "width": "200", "height": "150", "size": size}

    return {
        "id": gif_id, "title": "Happy dance  GIF",
        "images": {n: rendition(n) for n in ("original", "downsized_large", "fixed_width_small")},
    }


class FakeGiphy:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.entry = _entry()
        self.file = httpx.Response(200, content=_gif_bytes(), headers={"content-type": "image/gif"})
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if request.url.host == "api.giphy.com":
            if self.status != 200:
                return httpx.Response(self.status)
            if request.url.path.endswith(("/search", "/trending")):
                return httpx.Response(200, json={
                    "data": [self.entry, {"id": "bad/id", "images": {}}, "junk"],
                    "pagination": {"total_count": 100, "count": 24, "offset": int(request.url.params.get("offset", 0))},
                })
            return httpx.Response(200, json={"data": self.entry})
        return self.file


@pytest.fixture
def giphy(monkeypatch):
    fake = FakeGiphy()
    monkeypatch.setattr(settings, "giphy_api_key", "test-key")
    monkeypatch.setattr(
        gif_catalog, "build_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), follow_redirects=False),
    )
    return fake


# --- the search ----------------------------------------------------------------------


async def test_search_lists_gifs_and_skips_what_it_cannot_use(giphy):
    gifs, following = await gif_catalog.search("dance")
    assert [g.id for g in gifs] == ["abc123"]
    assert gifs[0].title == "Happy dance GIF" and gifs[0].public()["file"] == "/api/gifs/abc123/file"
    assert following == 24
    sent = giphy.requests[0].url
    assert sent.path.endswith("/search") and sent.params["q"] == "dance" and sent.params["api_key"] == "test-key"
    assert sent.params["rating"] == "pg-13"


async def test_a_blank_search_shows_what_is_trending(giphy):
    await gif_catalog.search("   ", offset=24)
    assert giphy.requests[0].url.path.endswith("/trending")
    assert giphy.requests[0].url.params["offset"] == "24"


async def test_a_gif_on_a_foreign_host_is_not_listed(giphy):
    giphy.entry = _entry(host="evil.example")
    assert (await gif_catalog.search("x"))[0] == []


async def test_without_a_key_the_search_says_how_to_get_one(monkeypatch):
    monkeypatch.setattr(settings, "giphy_api_key", "")
    with pytest.raises(gif_catalog.NotConfigured, match="GIPHY_API_KEY"):
        await gif_catalog.search("x")


@pytest.mark.parametrize(("status", "words"), [(403, "refused the key"), (429, "too many"), (500, "500")])
async def test_giphy_errors_are_said(giphy, status, words):
    giphy.status = status
    with pytest.raises(gif_catalog.GifUnavailable, match=words):
        await gif_catalog.search("x")


# --- fetching one --------------------------------------------------------------------


async def test_the_chosen_gif_is_fetched_from_giphys_media_host(giphy):
    data = await gif_catalog.fetch_gif("abc123")
    assert data[:4] == b"GIF8"
    assert giphy.requests[-1].url.host == "media2.giphy.com"
    assert "original" in str(giphy.requests[-1].url)


async def test_a_too_big_original_falls_back_to_a_smaller_copy(giphy, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    giphy.entry["images"]["original"]["size"] = str(5 * 1024 * 1024)
    await gif_catalog.fetch_gif("abc123")
    assert "downsized_large" in str(giphy.requests[-1].url)


async def test_a_redirect_off_giphy_is_not_followed(giphy):
    giphy.file = httpx.Response(302, headers={"location": "https://evil.example/x.gif"})
    with pytest.raises(gif_catalog.GifUnavailable, match="does not fetch"):
        await gif_catalog.fetch_gif("abc123")
    assert all(r.url.host != "evil.example" for r in giphy.requests)


async def test_something_that_is_not_a_gif_is_refused(giphy):
    buffer = io.BytesIO()
    Image.new("RGB", (9, 9)).save(buffer, "PNG")
    giphy.file = httpx.Response(200, content=buffer.getvalue())
    with pytest.raises(gif_catalog.GifUnavailable, match="not a GIF"):
        await gif_catalog.fetch_gif("abc123")


async def test_the_size_cap_applies_to_what_arrives(giphy, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    giphy.file = httpx.Response(200, content=b"GIF89a" + b"0" * (2 * 1024 * 1024))
    with pytest.raises(gif_catalog.GifUnavailable, match="larger than the upload limit"):
        await gif_catalog.fetch_gif("abc123")


@pytest.mark.parametrize("bad", ["../etc", "a b", "x", "a" * 80])
async def test_only_a_giphy_id_is_accepted(giphy, bad):
    with pytest.raises(gif_catalog.GifUnavailable):
        await gif_catalog.fetch_gif(bad)
    assert giphy.requests == []


# --- the routes ------------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False
    ) as c:
        yield c


async def _login(client):
    await client.post("/login", data={"password": "test-pw", "next": "/"})


async def test_the_routes_need_a_login(client):
    assert (await client.get("/api/gifs/search?q=x")).status_code in (303, 401)
    assert (await client.get("/api/gifs/abc123/file")).status_code in (303, 401)


async def test_the_search_route(client, giphy):
    await _login(client)
    body = (await client.get("/api/gifs/search?q=dance")).json()
    assert body["configured"] and body["gifs"][0]["id"] == "abc123" and body["next"] == 24
    file = await client.get("/api/gifs/abc123/file")
    assert file.status_code == 200 and file.headers["content-type"] == "image/gif"
    assert file.content[:4] == b"GIF8"


async def test_the_search_route_without_a_key_is_a_503_that_says_why(client, monkeypatch):
    monkeypatch.setattr(settings, "giphy_api_key", "")
    await _login(client)
    response = await client.get("/api/gifs/search?q=x")
    assert response.status_code == 503 and "GIPHY_API_KEY" in response.json()["error"]
    assert (await client.get("/api/gifs/status")).json() == {"configured": False}


# --- sending one ------------------------------------------------------------------------


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


def test_an_animated_gif_is_copied_untouched_and_a_still_one_is_not_a_gif(media):
    moving, still = media / "m.gif", media / "s.gif"
    moving.write_bytes(_gif_bytes())
    still.write_bytes(_gif_bytes(frames=1))
    assert image_service.is_animated_gif(moving) and not image_service.is_animated_gif(still)
    out = image_service.make_public_gif(moving, media / "out.gif")
    assert out.read_bytes() == moving.read_bytes()
    with pytest.raises(ValueError):
        image_service.make_public_gif(_png(media / "p.png"), media / "no.gif")
    assert not (media / "no.part").exists()


def _png(path):
    Image.new("RGB", (9, 9)).save(path, "PNG")
    return path


async def _post(session, media, *, gifs=1, photos=0, platforms=None):
    paths = []
    for i in range(gifs):
        (media / "uploads" / f"g{i}.gif").write_bytes(_gif_bytes())
        paths.append(str(media / "uploads" / f"g{i}.gif"))
    for i in range(photos):
        Image.new("RGB", (50, 40)).save(media / "uploads" / f"p{i}.jpg")
        paths.append(str(media / "uploads" / f"p{i}.jpg"))
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="Look", status="processing",
        platforms=platforms or {"mastodon": {}}, options={"image_paths": paths},
        scheduled_time=utcnow(),
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def test_an_animated_gif_is_sent_from_a_gif_copy_and_cleaned_up_after(session, media):
    post = await _post(session, media, gifs=1, photos=1)
    content, _ = await content_builder.build_content(session, post)
    assert [p.name for p in content.image_paths] == [f"post-{post.id}.gif", f"post-{post.id}-2.jpg"]
    assert content.image_paths[0].read_bytes()[:4] == b"GIF8"
    files = posting_service.image_post_files(post)
    assert content_builder.public_image_path(post.id, 0, gif=True) in files
    post.status = "posted"
    await session.commit()
    await posting_service.clear_post_media(session, post.id)
    assert not any(p.is_file() for p in files)


async def test_a_still_gif_is_sent_like_any_other_photo(session, media):
    (media / "uploads" / "still.gif").write_bytes(_gif_bytes(frames=1))
    post = await _post(session, media, gifs=0)
    post.options = {"image_paths": [str(media / "uploads" / "still.gif")]}
    await session.commit()
    content, _ = await content_builder.build_content(session, post)
    assert content.image_paths[0].suffix == ".jpg"


class Recorder(DryRunAdapter):
    def __init__(self, wrapped):
        super().__init__(wrapped)
        self.sent: PostContent | None = None

    async def post(self, content, options=None):
        self.sent = content
        return PostResult(external_id="x")


async def test_a_post_with_a_gif_fails_only_where_gifs_are_not_taken(session, media, monkeypatch):
    adapters = {"mastodon": Recorder(MastodonAdapter({})), "bluesky": Recorder(BlueskyAdapter({}))}

    async def fake(session, platform, *, force_dry_run=False):
        return adapters[platform]

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)
    post = await _post(session, media, platforms={"mastodon": {}, "bluesky": {}})
    post_id = post.id
    outcome = await posting_service.execute_post(session, post)
    by_platform = {r.platform: r for r in outcome.results}
    assert by_platform["mastodon"].ok and adapters["mastodon"].sent.image_paths[0].suffix == ".gif"
    assert not by_platform["bluesky"].ok and "animated GIF" in by_platform["bluesky"].error
    assert outcome.status == "partial", post_id


def test_a_gif_goes_alone(media):
    gif, photo = media / "a.gif", media / "p.jpg"
    gif.write_bytes(_gif_bytes())
    Image.new("RGB", (9, 9)).save(photo)
    content = PostContent(text="x", image_paths=[gif, photo])
    with pytest.raises(posting_service.PlatformError, match="on its own"):
        posting_service.shape_for_platform(content, MastodonAdapter({}), {})
    with pytest.raises(posting_service.PlatformError, match="on its own"):
        posting_service.shape_for_platform(content, FacebookAdapter({}), {})
    ok = posting_service.shape_for_platform(PostContent(text="x", image_paths=[gif]), FacebookAdapter({}), {})
    assert ok.content.image_paths == [gif]


async def test_compose_accepts_a_gif_and_the_notes_warn_about_platforms_that_cannot(client, session, media):
    await _login(client)
    later = format_local_input(utcnow() + timedelta(days=2))
    response = await client.post(
        "/compose",
        data={"content_type": "custom_text", "platforms": ["mastodon", "bluesky"], "custom_text": "Hi",
              "scheduled_time": later},
        files=[("images", ("move.gif", _gif_bytes(), "image/gif"))],
    )
    # Bluesky cannot send it: that is said at once, not found out when the post is due.
    assert "animated" in response.headers["location"] or "GIF" in response.headers["location"]
    assert (await session.execute(select(ScheduledPost))).first() is None
