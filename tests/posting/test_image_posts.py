"""Standalone image posts: a photo and an optional caption, no quote card."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import ScheduledPost
from hub.posting.services import image_service, posting_service
from hub.posting.services.content_builder import (
    ContentUnavailable,
    build_content,
    public_image_path,
)
from hub.posting.services.platforms import instagram
from hub.posting.services.platforms.base import PostContent
from hub.posting.services.platforms.instagram import InstagramAdapter
from hub.posting.timeutils import utcnow
from tests.posting.r2_fake import r2_url, use_r2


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
    use_r2(monkeypatch)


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

    assert seen["image_url"] == r2_url(settings.generated_dir / "post-7-ig.jpg")
    with Image.open(settings.generated_dir / "post-7-ig.jpg") as cropped:
        assert cropped.size == (1000, 1250)
    with Image.open(tall) as original:
        assert original.size == (1000, 4000)  # other platforms keep the whole photo


# --- deleting the files ---


def _cleanup_job(post_id: int):
    from hub.posting.services.scheduler_service import MEDIA_JOB_PREFIX, scheduler_service

    return scheduler_service.scheduler.get_job(f"{MEDIA_JOB_PREFIX}{post_id}")


async def test_files_are_deleted_a_minute_after_the_post_has_gone_out(session, tmp_path):
    from datetime import timedelta

    from hub.posting.timeutils import aware_utcnow

    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source)
    post_id = post.id

    outcome = await posting_service.execute_post(session, post)  # dry-run adapters

    assert outcome.status == "posted"
    # Not yet: a job a minute from now does it.
    assert source.exists() and public_image_path(post_id).exists()
    job = _cleanup_job(post_id)
    assert job is not None
    delay = job.trigger.run_date - aware_utcnow()
    assert timedelta(seconds=50) < delay <= timedelta(seconds=60)

    assert await posting_service.clear_post_media(session, post_id) == 2
    assert not source.exists()
    assert not public_image_path(post_id).exists()
    await session.rollback()
    row = await session.get(ScheduledPost, post_id)
    assert "image_paths" not in (row.options or {})
    assert row.generated_image_path is None


async def test_clearing_media_deletes_the_r2_copies_too(session, tmp_path, monkeypatch):
    """What Threads or Instagram fetched goes from R2 with the files: the sendable copies,
    never the upload, which was never there."""
    bucket = use_r2(monkeypatch)
    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source)
    post_id = post.id
    assert (await posting_service.execute_post(session, post)).status == "posted"

    await posting_service.clear_post_media(session, post_id)

    assert [p.name for p in bucket["deleted"]] == [public_image_path(post_id).name]


async def test_clearing_media_leaves_a_post_that_is_not_posted_alone(session, tmp_path):
    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source)
    assert await posting_service.clear_post_media(session, post.id) == 0
    assert source.exists()


async def test_a_photo_on_a_text_post_is_deleted_too(session, tmp_path):
    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source, content_type="custom_text", custom_text="Hello")
    post_id = post.id

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted"
    assert public_image_path(post_id).exists() and _cleanup_job(post_id) is not None
    await posting_service.clear_post_media(session, post_id)
    assert not source.exists() and not public_image_path(post_id).exists()


async def test_a_recurring_post_keeps_its_uploads_for_the_next_run(session, tmp_path):
    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(
        session, source, content_type="custom_text", custom_text="Hello",
        recurrence="0 9 * * *",
    )
    post_id = post.id

    await posting_service.execute_post(session, post)
    await posting_service.clear_post_media(session, post_id)

    assert source.exists()
    assert not public_image_path(post_id).exists()
    await session.rollback()
    row = await session.get(ScheduledPost, post_id)
    assert row.options["image_paths"] == [str(source)]


async def test_the_startup_sweep_catches_a_lost_delete_job(session, tmp_path):
    from datetime import timedelta

    source = _photo(tmp_path / "upload.jpg")
    post = await _image_post(session, source)
    post_id = post.id
    await posting_service.execute_post(session, post)

    # Posted just now: the sweep leaves it its full minute.
    assert await posting_service.sweep_posted_media(session, older_than_seconds=60) == 0
    assert source.exists()

    await session.rollback()
    row = await session.get(ScheduledPost, post_id)
    row.posted_at = utcnow() - timedelta(minutes=5)
    await session.commit()
    assert await posting_service.sweep_posted_media(session, older_than_seconds=60) == 2
    assert not source.exists()


async def test_files_are_kept_for_a_retry_when_the_post_did_not_fully_go_out(
    session, tmp_path, monkeypatch
):
    from tests.posting.test_posting import FailingAdapter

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


async def test_a_post_without_photos_has_no_files_to_clean_up(session):
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="x",
        platforms={"bluesky": {}}, scheduled_time=utcnow(), status="pending",
        cooldown_days=0, options=None,
    )
    assert posting_service.image_post_files(post) == []


# --- Compose ---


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
        ({}, "eleven", "at most 10"),
    ],
)
async def test_compose_refuses_a_bad_image_post(client, tmp_path, extra, files, message):
    upload = {
        "one": [_upload(tmp_path)],
        "eleven": [_upload(tmp_path, f"p{n}.jpg") for n in range(11)],
    }.get(files)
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


# --- several photos ---


async def test_compose_keeps_several_photos_in_the_order_given(client, session, tmp_path):
    response = await client.post(
        "/compose",
        data={"content_type": "image", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00"},
        files=[_upload(tmp_path, "first.jpg"), _upload(tmp_path, "second.jpg"),
               _upload(tmp_path, "third.jpg")],
    )
    assert response.status_code == 303 and "created" in response.headers["location"]

    await session.rollback()
    post = (await session.execute(select(ScheduledPost))).scalars().one()
    assert len(post.options["image_paths"]) == 3
    assert len(set(post.options["image_paths"])) == 3


async def test_each_photo_gets_its_own_public_copy(session, tmp_path):
    photos = [_photo(tmp_path / f"u{n}.jpg", (400 + n, 300)) for n in range(3)]
    post = await _image_post(
        session, photos[0], options={"image_paths": [str(p) for p in photos]}
    )

    content, _ = await build_content(session, post)

    expected = [public_image_path(post.id, n) for n in range(3)]
    assert content.image_paths == expected
    assert [p.name for p in expected] == [
        f"post-{post.id}.jpg", f"post-{post.id}-2.jpg", f"post-{post.id}-3.jpg"]
    assert all(p.is_file() for p in expected)


async def test_every_copy_and_upload_is_deleted_after_a_multi_photo_post(session, tmp_path):
    photos = [_photo(tmp_path / f"u{n}.jpg") for n in range(3)]
    post = await _image_post(
        session, photos[0], options={"image_paths": [str(p) for p in photos]}
    )
    post_id = post.id
    (settings.generated_dir / f"post-{post_id}-2-ig.jpg").write_bytes(b"x")  # a crop

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"
    await posting_service.clear_post_media(session, post_id)

    assert not any(p.exists() for p in photos)
    assert list(settings.generated_dir.glob(f"post-{post_id}*")) == []


async def test_deleting_one_posts_files_never_touches_another_with_a_longer_id(session, tmp_path):
    other = settings.generated_dir / "post-12345.jpg"
    other.write_bytes(b"x")
    source = _photo(tmp_path / "u.jpg")
    post = await _image_post(session, source)
    assert other not in posting_service.image_post_files(post)


# --- trimming to what a platform accepts ---


class _Recorder:
    """An adapter that only remembers what it was asked to post."""

    def __init__(self, name, max_images):
        from hub.posting.services.platforms.dryrun import DryRunAdapter

        self.inner = DryRunAdapter(None)
        self.name = name
        self.max_images = max_images
        self.sent = None

    async def post(self, content, options=None):
        from hub.posting.services.platforms.base import PostResult

        self.sent = list(content.image_paths)
        return PostResult(external_id=f"{self.name}-1", response={"ok": True})


async def test_a_platform_gets_only_as_many_images_as_it_takes(session, tmp_path, monkeypatch):
    from hub.posting.models import PostLog

    photos = [_photo(tmp_path / f"u{n}.jpg") for n in range(6)]
    post = await _image_post(
        session, photos[0],
        platforms={"small": {}, "big": {}, "unlimited": {}},
        options={"image_paths": [str(p) for p in photos]},
    )
    post_id = post.id
    adapters = {"small": _Recorder("small", 4), "big": _Recorder("big", 10),
                "unlimited": _Recorder("unlimited", None)}

    async def fake(session, platform, *, force_dry_run=False):
        return adapters[platform]

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)
    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted"
    assert len(adapters["small"].sent) == 4
    assert adapters["small"].sent == adapters["big"].sent[:4]  # the first four, in order
    assert len(adapters["big"].sent) == 6 and len(adapters["unlimited"].sent) == 6

    await session.rollback()
    logs = {
        row.platform: row.response_json
        for row in (await session.execute(
            select(PostLog).where(PostLog.post_id == post_id))).scalars()
    }
    assert "4 of 6 images" in logs["small"]
    assert "images_sent" not in logs["big"] and "images_sent" not in logs["unlimited"]


def test_each_platforms_image_cap():
    from hub.posting.services.platforms.bluesky import BlueskyAdapter
    from hub.posting.services.platforms.facebook import FacebookAdapter
    from hub.posting.services.platforms.mastodon import MastodonAdapter
    from hub.posting.services.platforms.reddit import RedditAdapter
    from hub.posting.services.platforms.threads import ThreadsAdapter

    assert BlueskyAdapter.max_images == 4
    assert MastodonAdapter.max_images == 4
    assert FacebookAdapter.max_images == 10
    assert InstagramAdapter.max_images == 10
    assert ThreadsAdapter.max_images == 20
    assert RedditAdapter.max_images == 1


# --- carousels ---


def _meta_handler(seen, *, host_paths=("/media", "/threads")):
    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.method == "POST" and request.url.path.endswith(("/media", "/threads")):
            seen.append(params)
            return httpx.Response(200, json={"id": f"c{len(seen)}"})
        if request.url.path.endswith(("/media_publish", "/threads_publish")):
            seen.append({"publish": params["creation_id"]})
            return httpx.Response(200, json={"id": "final"})
        if request.method == "GET" and "status" in params.get("fields", ""):
            return httpx.Response(200, json={"status_code": "FINISHED", "status": "FINISHED"})
        return httpx.Response(200, json={"permalink": "https://x.test/p/1"})

    return handler


async def test_instagram_posts_several_photos_as_a_carousel(monkeypatch):
    seen: list[dict] = []
    _instagram(monkeypatch, _meta_handler(seen))
    photos = [_photo(settings.generated_dir / f"post-9{n}.jpg", (1000, 4000 if n == 1 else 1000))
              for n in range(3)]

    adapter = InstagramAdapter({"ig_user_id": "1", "access_token": "tok"})
    result = await adapter.post(
        PostContent(text="three photos", image_paths=photos, image_alt="a scene")
    )

    children = [p for p in seen if p.get("is_carousel_item") == "true"]
    parent = next(p for p in seen if p.get("media_type") == "CAROUSEL")
    assert len(children) == 3
    assert all(c["alt_text"] == "a scene" for c in children)
    assert parent["children"] == "c1,c2,c3" and parent["caption"] == "three photos"
    assert seen[-1] == {"publish": "c4"}  # the parent, not a child
    assert children[1]["image_url"] == r2_url(settings.generated_dir / "post-91-ig.jpg")  # the tall one was cropped
    assert result.response["images"] == 3


async def test_a_single_photo_is_still_not_a_carousel(monkeypatch):
    seen: list[dict] = []
    _instagram(monkeypatch, _meta_handler(seen))
    photo = _photo(settings.generated_dir / "post-5.jpg", (1000, 1000))

    await InstagramAdapter({"ig_user_id": "1", "access_token": "tok"}).post(
        PostContent(text="one", image_paths=[photo])
    )

    assert "is_carousel_item" not in seen[0] and "media_type" not in seen[0]
    assert seen[0]["image_url"] == r2_url(settings.generated_dir / "post-5.jpg")


def test_instagram_validates_every_photo_not_just_the_first(monkeypatch):
    use_r2(monkeypatch)
    good = settings.generated_dir / "post-1.jpg"
    bad = settings.generated_dir / "post-2.png"
    _photo(good)
    Image.new("RGB", (10, 10)).save(bad, "PNG")
    adapter = InstagramAdapter({"ig_user_id": "1", "access_token": "tok"})

    with pytest.raises(Exception, match="JPEG"):
        adapter.validate(PostContent(text="x", image_paths=[good, bad]))
    with pytest.raises(Exception, match="at most 10"):
        adapter.validate(PostContent(text="x", image_paths=[good] * 11))


async def test_threads_posts_several_photos_as_a_carousel(monkeypatch):
    from hub.posting.services.platforms import threads
    from hub.posting.services.platforms.threads import ThreadsAdapter

    seen: list[dict] = []
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(
        threads,
        "build_client",
        lambda: httpx.AsyncClient(
            base_url=threads.HOST, transport=httpx.MockTransport(_meta_handler(seen))
        ),
    )
    use_r2(monkeypatch)
    photos = [_photo(settings.generated_dir / f"post-8{n}.jpg") for n in range(2)]

    await ThreadsAdapter({"access_token": "tok"}).post(
        PostContent(text="two on threads", image_paths=photos),
        {"topic_tag": "books"},
    )

    children = [p for p in seen if p.get("is_carousel_item") == "true"]
    parent = next(p for p in seen if p.get("media_type") == "CAROUSEL")
    assert len(children) == 2 and all(c["media_type"] == "IMAGE" for c in children)
    assert parent["children"] == "c1,c2"
    assert parent["text"] == "two on threads" and parent["topic_tag"] == "books"
    assert seen[-1] == {"publish": "c3"}


# --- a photo on any post type reaches every Meta platform ---


@pytest.mark.parametrize("content_type", ["custom_text", "news_link"])
async def test_a_photo_on_a_text_post_passes_instagram_and_threads(
    session, tmp_path, monkeypatch, content_type
):
    """Before, the raw upload path was sent and both refused it: they fetch by
    URL, and only generated/ is public."""
    from hub.posting.services.platforms.threads import ThreadsAdapter

    use_r2(monkeypatch)
    source = _photo(settings.uploads_dir / "shot.png", fmt="PNG")
    post = await _image_post(
        session, source, content_type=content_type, custom_text="Look at this"
    )

    content, _ = await build_content(session, post)

    assert content.image_paths == [public_image_path(post.id)]
    InstagramAdapter({"ig_user_id": "1", "access_token": "t"}).validate(content)
    ThreadsAdapter({"threads_user_id": "1", "access_token": "t"}).validate(content)


async def test_instagram_publishes_a_text_posts_photo_from_its_public_copy(
    session, tmp_path, monkeypatch
):
    seen: list[dict] = []
    _instagram(monkeypatch, _meta_handler(seen))
    source = _photo(settings.uploads_dir / "shot.jpg", (1000, 1000))
    post = await _image_post(session, source, content_type="custom_text", custom_text="Hi")

    content, _ = await build_content(session, post)
    await InstagramAdapter({"ig_user_id": "1", "access_token": "tok"}).post(content)

    created = next(p for p in seen if "image_url" in p)
    assert created["image_url"] == r2_url(settings.generated_dir / f"post-{post.id}.jpg")


async def test_a_missing_photo_on_a_text_post_is_left_out_not_fatal(session, tmp_path):
    post = await _image_post(
        session, tmp_path / "gone.jpg", content_type="custom_text", custom_text="Still posts"
    )
    content, _ = await build_content(session, post)
    assert content.image_paths == [] and content.text == "Still posts"
