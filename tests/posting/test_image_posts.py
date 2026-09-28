"""Standalone image posts: a photo and an optional caption, no quote card."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from app.config import settings
from app.models import ScheduledPost
from app.timeutils import utcnow
from services import image_service, posting_service
from services.content_builder import ContentUnavailable, build_content, public_image_path
from services.platforms import instagram
from services.platforms.base import PostContent
from services.platforms.instagram import InstagramAdapter


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


def _photo(path, size=(600, 400), mode="RGB", fmt="JPEG", **save):
    colour = (200, 30, 30, 255) if mode == "RGBA" else (200, 30, 30)
    Image.new(mode, size, colour).save(path, fmt, **save)
    return path


async def _image_post(session, source, **kwargs):
    defaults = {
        "source": "manual",
        "content_type": "image",
        "custom_text": "A caption.",
        "platforms": {"bluesky": {}},
        "scheduled_time": utcnow(),
        "status": "processing",
        "cooldown_days": 0,
        "max_retries": 2,
        "options": {"image_paths": [str(source)]},
    }
    defaults.update(kwargs)
    post = ScheduledPost(**defaults)
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


# --- the sendable copy ---


def test_make_public_jpeg_honours_exif_orientation(tmp_path):
    source = tmp_path / "phone.jpg"
    image = Image.new("RGB", (300, 100), (10, 10, 10))
    exif = image.getexif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to display
    image.save(source, "JPEG", exif=exif)

    out = image_service.make_public_jpeg(source, tmp_path / "out.jpg")
    with Image.open(out) as result:
        assert result.size == (100, 300)  # posted upright, not sideways


def test_make_public_jpeg_flattens_transparency_onto_white(tmp_path):
    source = tmp_path / "logo.png"
    Image.new("RGBA", (50, 50), (0, 0, 0, 0)).save(source)

    out = image_service.make_public_jpeg(source, tmp_path / "out.jpg")
    with Image.open(out) as result:
        assert result.format == "JPEG" and result.mode == "RGB"
        assert min(result.getpixel((25, 25))) > 245  # white, not black


def test_make_public_jpeg_caps_the_long_side(tmp_path):
    source = _photo(tmp_path / "big.png", (5000, 1000), fmt="PNG")
    out = image_service.make_public_jpeg(source, tmp_path / "out.jpg")
    with Image.open(out) as result:
        assert max(result.size) == image_service.POST_IMAGE_MAX_SIDE
    assert not (tmp_path / "out.part").exists()


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ((1000, 4000), (1000, 1250)),  # a tall screenshot -> 4:5
        ((4000, 1000), (1910, 1000)),  # a panorama -> 1.91:1
    ],
)
def test_crop_to_ratio_brings_a_photo_into_instagrams_range(tmp_path, size, expected):
    source = _photo(tmp_path / "in.jpg", size)
    out = image_service.crop_to_ratio(source, tmp_path / "in-ig.jpg")
    assert out != source
    with Image.open(out) as result:
        assert result.size == expected


def test_crop_to_ratio_leaves_a_fitting_photo_alone(tmp_path):
    source = _photo(tmp_path / "in.jpg", (1080, 1350))
    dest = tmp_path / "in-ig.jpg"
    assert image_service.crop_to_ratio(source, dest) == source
    assert not dest.exists()


# --- building the post ---


async def test_an_image_post_is_built_from_a_public_jpeg_copy(session, tmp_path):
    source = _photo(tmp_path / "upload.png", (800, 800), mode="RGBA", fmt="PNG")
    post = await _image_post(session, source, options={
        "image_paths": [str(source)], "image_alt": "A red square"})

    content, effects = await build_content(session, post)

    copy = public_image_path(post.id)
    assert content.image_paths == [copy] and copy.is_file()
    assert copy.parent == settings.generated_dir  # the only public folder
    assert content.text == "A caption." and content.image_alt == "A red square"
    assert effects["generated_image_path"] == str(copy)


async def test_a_retry_reuses_the_copy(session, tmp_path):
    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source)
    await build_content(session, post)
    copy = public_image_path(post.id)
    first = copy.stat().st_mtime_ns

    source.unlink()  # the original is not needed again once a copy exists
    content, _ = await build_content(session, post)
    assert content.image_paths == [copy] and copy.stat().st_mtime_ns == first


async def test_a_missing_photo_is_reported_not_retried(session, tmp_path):
    post = await _image_post(session, tmp_path / "gone.jpg")
    with pytest.raises(ContentUnavailable, match="missing from disk"):
        await build_content(session, post)


# --- Instagram ---


def _instagram(monkeypatch, handler):
    monkeypatch.setattr(
        instagram,
        "build_client",
        lambda *a, **k: httpx.AsyncClient(
            base_url=instagram.API_BASE, transport=httpx.MockTransport(handler)
        ),
    )
    monkeypatch.setattr(instagram, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(settings, "public_base_url", "https://posts.example.com")


async def test_instagram_posts_a_cropped_copy_of_an_out_of_range_photo(monkeypatch, tmp_path):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/media") and request.method == "POST":
            seen["image_url"] = dict(request.url.params)["image_url"]
            return httpx.Response(200, json={"id": "c1"})
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "m1"})
        if path.endswith("/c1"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        return httpx.Response(200, json={"permalink": "https://instagram.test/p/1"})

    _instagram(monkeypatch, handler)
    tall = _photo(settings.generated_dir / "post-7.jpg", (1000, 4000))

    adapter = InstagramAdapter({"ig_user_id": "1", "access_token": "tok"})
    await adapter.post(PostContent(text="hi", image_paths=[tall]))

    assert seen["image_url"].endswith("/media/generated/post-7-ig.jpg")
    with Image.open(settings.generated_dir / "post-7-ig.jpg") as cropped:
        assert cropped.size == (1000, 1250)
    with Image.open(tall) as original:
        assert original.size == (1000, 4000)  # other platforms keep the whole photo


# --- deleting the files ---


async def test_files_are_deleted_once_the_post_has_gone_out(session, tmp_path):
    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source)
    post_id = post.id

    outcome = await posting_service.execute_post(session, post)  # dry-run adapters

    assert outcome.status == "posted"
    assert not source.exists()
    assert not public_image_path(post_id).exists()


async def test_files_are_kept_for_a_retry_when_the_post_did_not_fully_go_out(
    session, tmp_path, monkeypatch
):
    from tests.test_posting import FailingAdapter

    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source, platforms={"bluesky": {}, "mastodon": {}}, max_retries=0)
    post_id = post.id

    real = posting_service.registry.get_adapter

    async def fake(session, platform, *, force_dry_run=False):
        if platform == "mastodon":
            return FailingAdapter("mastodon", retryable=False)
        return await real(session, platform, force_dry_run=force_dry_run)

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)
    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "partial"
    assert source.exists() and public_image_path(post_id).exists()


async def test_only_image_posts_have_files_to_clean_up(session):
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="x",
        platforms={"bluesky": {}}, scheduled_time=utcnow(), status="pending",
        cooldown_days=0, options={"image_paths": ["/somewhere/keep.jpg"]},
    )
    assert posting_service.image_post_files(post) == []


# --- Compose ---


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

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


def _upload(tmp_path, name="p.jpg"):
    return ("images", (name, _photo(tmp_path / name).read_bytes(), "image/jpeg"))


async def test_compose_accepts_an_image_post_without_a_caption(client, session, tmp_path):
    response = await client.post(
        "/compose",
        data={"content_type": "image", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00", "image_alt": "A red field"},
        files=[_upload(tmp_path)],
    )
    assert response.status_code == 303 and "created" in response.headers["location"]

    await session.rollback()
    post = (await session.execute(select(ScheduledPost))).scalars().one()
    assert post.content_type == "image" and post.custom_text is None
    assert post.options["image_alt"] == "A red field"
    assert len(post.options["image_paths"]) == 1


@pytest.mark.parametrize(
    ("extra", "files", "message"),
    [
        ({}, "none", "Attach"),
        ({"recurrence": "0 9 * * *"}, "one", "cannot repeat"),
        ({}, "two", "one image"),
    ],
)
async def test_compose_refuses_a_bad_image_post(client, tmp_path, extra, files, message):
    upload = {"one": [_upload(tmp_path)], "two": [_upload(tmp_path, "a.jpg"), _upload(tmp_path, "b.jpg")]}.get(files)
    response = await client.post(
        "/compose",
        data={"content_type": "image", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00", **extra},
        files=upload or None,
    )
    assert response.status_code == 303
    assert "error" in response.headers["location"]
    assert message.lower() in response.headers["location"].lower().replace("+", " ")
    # Nothing rejected may leave its upload behind.
    assert list(settings.uploads_dir.glob("*")) == []


async def test_cancelling_an_image_post_removes_its_photo(client, session, tmp_path):
    source = _photo(settings.uploads_dir / "up.jpg")
    post = await _image_post(session, source, status="pending")
    post_id = post.id

    response = await client.post(f"/api/posts/{post_id}/cancel")
    assert response.status_code == 200 and not source.exists()
