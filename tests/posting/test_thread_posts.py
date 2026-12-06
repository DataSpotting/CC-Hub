"""A thread's posts each have their own photos, hashtags and Threads topic."""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import PostLog, ScheduledPost
from hub.posting.services import content_builder, posting_service, thread_split
from hub.posting.services.platforms.base import PostContent, PostResult
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter
from hub.posting.timeutils import format_local_input, utcnow


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


def _photo(path, colour=(200, 30, 30)):
    Image.new("RGB", (200, 120), colour).save(path, "JPEG")
    return str(path)


def _gif(path, frames=3):
    shots = [Image.new("RGB", (40, 40), (i * 80, 20, 200 - i * 60)) for i in range(frames)]
    shots[0].save(path, "GIF", save_all=True, append_images=shots[1:], duration=80, loop=0)
    return str(path)


# --- stored shape ------------------------------------------------------------


def test_a_plain_thread_reads_with_empty_meta():
    thread = content_builder.thread_options({"thread": {"parts": ["One.", "Two."], "numbered": True}})
    assert thread == {"parts": ["One.", "Two."], "numbered": True, "meta": [{}, {}]}


def test_meta_stays_with_its_part_when_a_blank_part_is_dropped():
    thread = content_builder.thread_options({"thread": {
        "parts": ["One.", "  ", "Two."], "numbered": False,
        "meta": [{"topic": "A"}, {"topic": "gone"}, {"topic": "B", "hashtags": ["#x y", "x"]}],
    }})
    assert thread["parts"] == ["One.", "Two."]
    assert thread["meta"] == [{"topic": "A"}, {"topic": "B", "hashtags": ["xy", "x"]}]


def test_bad_meta_is_healed_not_trusted():
    meta = content_builder.part_meta({"images": [0, -1, "2", True, 0, 3], "topic": "No # tags.", "hashtags": "x"})
    assert meta == {"images": [0, 3]}
    assert content_builder.part_meta("junk") == {}


# --- splitting remembers which part each post came from ----------------------


def test_origins_follow_parts_that_split_and_tags_go_on_a_parts_last_post():
    long = " ".join(f"Sentence number {i} is here." for i in range(1, 12))
    split = thread_split.split_thread(
        [long, "Short."], 100, len, numbered=False, part_tags=["#a #b", "#c"],
    )
    assert split.origins[-1] == 1 and set(split.origins) == {0, 1}
    last_of_first = max(i for i, o in enumerate(split.origins) if o == 0)
    assert split.posts[last_of_first].endswith("\n\n#a #b")
    assert split.posts[-1] == "Short.\n\n#c"
    assert all("#" not in p for i, p in enumerate(split.posts) if i not in (last_of_first, len(split.posts) - 1))


def test_a_parts_tags_that_do_not_fit_are_left_off_and_reported():
    split = thread_split.split_thread(
        ["x" * 90, "y"], 100, len, numbered=False, part_tags=["#" + "t" * 20 + " #other", None],
    )
    assert split.posts[0] == "x" * 90
    assert split.part_tags_dropped == ["#" + "t" * 20, "#other"]


# --- shaping -------------------------------------------------------------------


def _content(media, **extra):
    a, b = _photo(media / "a.jpg"), _photo(media / "b.jpg", (30, 200, 30))
    from pathlib import Path

    return PostContent(
        text="One.\n\nTwo.", thread=["One.", "Two."],
        image_paths=[Path(a), Path(b)],
        thread_images=[[Path(a)], [Path(b)]],
        **extra,
    )


def test_each_post_gets_its_own_photo(media):
    shaped = posting_service.shape_for_platform(_content(media), BlueskyAdapter({}), {})
    assert [p.name for p in shaped.content.image_paths] == ["a.jpg"]
    assert [m["images"] for m in shaped.thread_media] == [[str(media / "a.jpg")], [str(media / "b.jpg")]]


def test_without_placed_photos_the_first_post_keeps_them_all(media):
    content = _content(media)
    content.thread_images = []
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert len(shaped.content.image_paths) == 2
    assert all(not m["images"] for m in shaped.thread_media)


def test_a_platform_without_threads_gets_every_photo_on_its_one_post(media):
    shaped = posting_service.shape_for_platform(_content(media), FacebookAdapter({}), {})
    assert len(shaped.content.image_paths) == 2 and shaped.thread == []


def test_a_parts_hashtags_go_on_its_post_and_not_where_tags_are_unused(media):
    content = PostContent(
        text="One.\n\nTwo.", thread=["One.", "Two."],
        thread_hashtags=[["alpha"], ["beta", "gamma"]],
    )
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert shaped.thread == ["One.\n\n#alpha", "Two.\n\n#beta #gamma"]
    shaped = posting_service.shape_for_platform(content, ThreadsAdapter({}), {})
    assert shaped.thread == ["One.", "Two."]


def test_a_part_tag_is_not_repeated_by_the_posts_own_tags():
    content = PostContent(
        text="One.\n\nTwo.", thread=["One.", "Two."],
        thread_hashtags=[[], ["beta"]], hashtags=["beta", "omega"],
    )
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert shaped.thread[-1] == "Two.\n\n#beta #omega"


def test_each_threads_post_has_its_own_topic():
    content = PostContent(
        text="One.\n\nTwo.\n\nThree.", thread=["One.", "Two.", "Three."],
        thread_topics=["Economy", "", "Sport"], topic="News",
    )
    shaped = posting_service.shape_for_platform(content, ThreadsAdapter({}), {})
    assert [m["topic"] for m in shaped.thread_media] == ["Economy", None, "Sport"]
    # A post with no topic of its own keeps what the post as a whole has.
    assert shaped.options == {"topic_tag": "News"}
    # Bluesky has no topic field at all.
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert [m["topic"] for m in shaped.thread_media] == [None, None, None]


def test_a_gif_has_to_be_alone_and_only_where_it_is_taken(media):
    from pathlib import Path

    gif, photo = Path(_gif(media / "a.gif")), Path(_photo(media / "p.jpg"))
    alone = PostContent(text="One.\n\nTwo.", thread=["One.", "Two."], image_paths=[gif, photo],
                        thread_images=[[gif], [photo]])
    shaped = posting_service.shape_for_platform(alone, MastodonAdapter({}), {})
    assert shaped.content.image_paths == [gif]

    mixed = PostContent(text="One.\n\nTwo.", thread=["One.", "Two."], image_paths=[gif, photo],
                        thread_images=[[gif, photo], []])
    with pytest.raises(posting_service.PlatformError, match="on its own"):
        posting_service.shape_for_platform(mixed, MastodonAdapter({}), {})
    with pytest.raises(posting_service.PlatformError, match="does not take an animated GIF"):
        posting_service.shape_for_platform(alone, BlueskyAdapter({}), {})


# --- building from a stored post ---------------------------------------------------


async def _post(session, media, meta, *, images=2, parts=("One.", "Two.", "Three."), platforms=None):
    paths = [_photo(media / f"u{i}.jpg", (i * 40, 90, 90)) for i in range(images)]
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="\n\n".join(parts),
        platforms=platforms or {"bluesky": {}},
        options={"image_paths": paths, "thread": {"parts": list(parts), "numbered": False, "meta": meta}},
        scheduled_time=utcnow(), status="processing",
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def test_content_carries_each_parts_photos_hashtags_and_topic(session, media):
    post = await _post(session, media, [{"images": [1]}, {"hashtags": ["a"], "topic": "T"}, {}])
    content, _ = await content_builder.build_content(session, post)
    names = [[p.name for p in group] for group in content.thread_images]
    # Photo 0 was claimed by nobody, so it joins the first post, after photo 1.
    assert names == [[f"post-{post.id}-2.jpg", f"post-{post.id}.jpg"], [], []]
    assert content.thread_hashtags == [[], ["a"], []]
    assert content.thread_topics == ["", "T", ""]


async def test_a_thread_without_settings_builds_as_it_always_did(session, media):
    post = await _post(session, media, [{}, {}, {}])
    content, _ = await content_builder.build_content(session, post)
    assert content.thread_images == [] and content.thread_hashtags == [] and content.thread_topics == []
    assert len(content.image_paths) == 2


# --- the whole send ------------------------------------------------------------------


class Recorder(DryRunAdapter):
    def __init__(self, wrapped):
        super().__init__(wrapped)
        self.first: PostContent | None = None
        self.first_options: dict | None = None
        self.replies: list[dict] = []

    async def post(self, content, options=None):
        self.first, self.first_options = content, options
        return PostResult(external_id="first", response={"uri": "at://r/0", "cid": "c"})

    async def post_reply(self, root, parent, text, options=None, images=None):
        self.replies.append({"text": text, "images": [p.name for p in images or []], "options": options})
        return PostResult(external_id=f"r{len(self.replies)}", response={"uri": "at://r/1", "cid": "c"})


@pytest.fixture
def use_adapter(monkeypatch):
    monkeypatch.setattr(posting_service, "THREAD_REPLY_DELAYS", (0.0, 0.0))

    def apply(adapter):
        async def fake(session, platform, *, force_dry_run=False):
            return adapter

        monkeypatch.setattr(posting_service.registry, "get_adapter", fake)

    return apply


async def test_replies_are_sent_with_their_photos_and_topics(session, media, use_adapter, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://example.org")
    adapter = Recorder(ThreadsAdapter({}))
    use_adapter(adapter)
    post = await _post(
        session, media,
        [{"images": [0]}, {"images": [1], "topic": "Economy"}, {"topic": "Sport"}],
        platforms={"threads": {}},
    )
    post_id = post.id
    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"
    assert [p.name for p in adapter.first.image_paths] == [f"post-{post_id}.jpg"]
    assert adapter.replies[0]["images"] == [f"post-{post_id}-2.jpg"]
    assert adapter.replies[0]["options"]["topic_tag"] == "Economy"
    assert adapter.replies[1]["images"] == [] and adapter.replies[1]["options"]["topic_tag"] == "Sport"

    await session.rollback()
    log = (await session.execute(select(PostLog).where(PostLog.post_id == post_id, PostLog.status == "success"))).scalar_one()
    progress = posting_service.log_thread(log)
    assert progress["sent"] == 3
    assert [m["topic"] for m in progress["media"]] == [None, "Economy", "Sport"]


# --- Compose and the edit page -----------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security
    from hub.posting.services.scheduler_service import scheduler_service

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(scheduler_service, "register", lambda *a: None)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app), base_url="http://testserver", follow_redirects=False
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def _later() -> str:
    return format_local_input(utcnow() + timedelta(days=2))


def _uploads(media, count):
    handles = []
    for i in range(count):
        path = media / f"up{i}.jpg"
        _photo(path, (i * 60, 100, 100))
        handles.append(("images", (path.name, path.read_bytes(), "image/jpeg")))
    return handles


THREE = {
    "content_type": "thread",
    "platforms": ["bluesky", "threads"],
    "thread_part": ["First.", "Second.", "Third."],
    "scheduled_time": "",
}


async def test_compose_keeps_each_boxs_tags_topic_and_photos(client, session, media):
    response = await client.post(
        "/compose",
        data={**THREE, "scheduled_time": _later(),
              "thread_tags": ["#one", "", "two, three"],
              "thread_topic": ["", "Economy", ""],
              "photo_post": ["3", "1"]},
        files=_uploads(media, 2),
    )
    assert response.status_code == 303 and "created" in response.headers["location"]
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    thread = content_builder.thread_options(post.options)
    assert thread["meta"] == [
        {"hashtags": ["one"]},
        {"topic": "Economy"},
        {"hashtags": ["two", "three"], "images": [0]},
    ]
    assert len(post.options["image_paths"]) == 2


async def test_photos_all_on_the_first_post_store_nothing_extra(client, session, media):
    await client.post(
        "/compose",
        data={**THREE, "scheduled_time": _later(), "photo_post": ["1", ""]},
        files=_uploads(media, 2),
    )
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert "meta" not in post.options["thread"]


async def test_a_photo_for_a_blank_box_goes_on_the_first_post(client, session, media):
    await client.post(
        "/compose",
        data={**THREE, "thread_part": ["First.", "", "Third."], "scheduled_time": _later(),
              "photo_post": ["2", "3"]},
        files=_uploads(media, 2),
    )
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    # The box numbered 3 became post 2; the photo for the blank box 2 fell to post 1.
    assert content_builder.thread_options(post.options)["meta"] == [{}, {"images": [1]}]


@pytest.mark.parametrize("topic", ["No #hash", "Dot.", "A & B", "x" * 51])
async def test_a_bad_topic_is_refused(client, session, topic):
    response = await client.post(
        "/compose",
        data={**THREE, "scheduled_time": _later(), "thread_topic": ["", topic, ""]},
    )
    assert "error=" in response.headers["location"]
    assert (await session.execute(select(ScheduledPost))).first() is None


async def test_a_post_may_be_only_a_photo(client, session, media):
    response = await client.post(
        "/compose",
        data={"content_type": "custom_text", "platforms": "bluesky", "scheduled_time": _later(),
              "image_alt": "A red square"},
        files=_uploads(media, 1),
    )
    assert response.status_code == 303 and "created" in response.headers["location"]
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert post.options["image_alt"] == "A red square"


async def test_the_edit_page_shows_and_saves_the_placement(client, session, media):
    first, second = _photo(media / "uploads" / "a.jpg"), _photo(media / "uploads" / "b.jpg", (9, 99, 9))
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="A\n\nB",
        platforms={"bluesky": {}, "threads": {}}, status="pending",
        scheduled_time=utcnow() + timedelta(days=1),
        options={"image_paths": [first, second], "thread": {
            "parts": ["A", "B"], "numbered": False,
            "meta": [{"images": [0], "hashtags": ["x"]}, {"images": [1], "topic": "Sport"}],
        }},
    )
    session.add(post)
    await session.commit()
    post_id = post.id

    html = (await client.get(f"/posts/{post_id}/edit")).text
    assert 'name="thread_topic"' in html and 'value="Sport"' in html and 'value="#x"' in html
    assert 'data-post="1"' in html and 'data-post="2"' in html

    response = await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": ["bluesky", "threads"],
              "thread_part": ["A", "B"], "thread_tags": ["", "y"], "thread_topic": ["Economy", ""],
              "keep_images": ["0", "1"], "photo_post": ["2", "2"]},
    )
    assert response.status_code == 303 and "error" not in response.headers["location"]
    await session.rollback()
    saved = await session.get(ScheduledPost, post_id, populate_existing=True)
    assert content_builder.thread_options(saved.options)["meta"] == [
        {"topic": "Economy"},
        {"hashtags": ["y"], "images": [0, 1]},
    ]


async def test_check_judges_each_posts_photos(client, session, media):
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="A\n\nB",
        platforms={"bluesky": {}}, status="pending", scheduled_time=utcnow() + timedelta(days=1),
        options={"thread": {"parts": ["A", "B"], "numbered": False}},
    )
    session.add(post)
    await session.commit()
    gif = media / "move.gif"
    _gif(gif)
    response = await client.post(
        f"/api/posts/{post.id}/check",
        data={"platforms": "bluesky", "thread_part": ["A", "B"], "photo_post": ["2"]},
        files=[("images", ("move.gif", gif.read_bytes(), "image/gif"))],
    )
    verdict = response.json()["platforms"]["bluesky"]
    assert verdict["ok"] is False and "GIF" in verdict["error"]
