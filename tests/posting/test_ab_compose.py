"""Compose's Make A/B test: the composed post is B, A is the same post without the thing tested."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import PostTest, PostTestMember, ScheduledPost
from hub.posting.services import ab_tests, ab_variants


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)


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
    registered = []
    monkeypatch.setattr(app_main.scheduler_service, "register", lambda pid, when: registered.append((pid, when)))
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver",
                           follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        c.registered = registered
        yield c


def _upload(tmp_path, name="p.jpg"):
    path = tmp_path / name
    Image.new("RGB", (400, 300), (200, 30, 30)).save(path, "JPEG")
    return ("images", (name, path.read_bytes(), "image/jpeg"))


BASE = {"content_type": "custom_text", "platforms": "bluesky", "scheduled_time": "2099-01-05T09:00",
        "custom_text": "Rents rose again in Austin this month", "ab_test": "on"}


async def _test_and_posts(session):
    await session.rollback()
    test = (await session.execute(select(PostTest))).scalars().one()
    members = (await session.execute(select(PostTestMember))).scalars().all()
    posts = {}
    for m in members:
        variant = next(v for v in (await ab_tests.load_test(session, test.id)).variants if v.id == m.variant_id)
        posts[variant.label] = await session.get(ScheduledPost, m.scheduled_post_id)
    return test, posts


async def test_a_photo_test_schedules_both_versions_hours_apart(client, session, tmp_path):
    answer = await client.post("/compose", data={**BASE, "ab_change": "photo", "ab_gap_hours": "3",
                                                 "ab_expectation": "The photo wins"},
                               files=[_upload(tmp_path)])
    assert answer.status_code == 303 and answer.headers["location"].startswith("/tests/")
    test, posts = await _test_and_posts(session)
    assert test.source == "compose" and test.change_kind == "photo" and test.expectation == "The photo wins"
    a, b = posts["A"], posts["B"]
    assert len(b.options["image_paths"]) == 1 and "image_paths" not in (a.options or {})
    assert a.custom_text == b.custom_text
    assert b.scheduled_time - a.scheduled_time == timedelta(hours=3), "the first test puts A first"
    assert {pid for pid, _ in client.registered} == {a.id, b.id}
    descriptions = {v.label: v.description for v in (await ab_tests.load_test(session, test.id)).variants}
    assert descriptions == {"A": "no photo", "B": "with the photo"}


async def test_the_order_alternates_from_test_to_test(client, session, tmp_path):
    await client.post("/compose", data={**BASE, "ab_change": "hashtags", "hashtags": "#austin #rent"})
    await client.post("/compose", data={**BASE, "platforms": "mastodon", "ab_change": "hashtags",
                                        "hashtags": "#austin #rent"})
    await session.rollback()
    tests = (await session.execute(select(PostTest).order_by(PostTest.id))).scalars().all()
    order = []
    for test in tests:
        loaded = await ab_tests.load_test(session, test.id)
        times = {}
        for v in loaded.variants:
            (m,) = v.members
            times[v.label] = (await session.get(ScheduledPost, m.scheduled_post_id)).scheduled_time
        order.append(min(times, key=times.get))
    assert order == ["A", "B"]


async def test_a_link_test_drops_the_link_and_its_markers_from_a(client, session):
    await client.post("/compose", data={**BASE, "custom_text": "Read the report [link 1] today",
                                        "links": "https://example.com/report", "ab_change": "link"})
    _test, posts = await _test_and_posts(session)
    assert posts["B"].options["links"] == ["https://example.com/report"]
    assert "links" not in (posts["A"].options or {})
    assert "[link" not in posts["A"].custom_text
    assert posts["A"].custom_text.startswith("Read the report") and posts["A"].custom_text.endswith("today")


async def test_a_wording_test_uses_the_b_box(client, session):
    await client.post("/compose", data={**BASE, "ab_change": "wording",
                                        "ab_text": "Why do Austin rents keep rising?"})
    _test, posts = await _test_and_posts(session)
    assert posts["A"].custom_text == BASE["custom_text"]
    assert posts["B"].custom_text == "Why do Austin rents keep rising?"


@pytest.mark.parametrize("extra,message", [
    ({"platforms": ["bluesky", "mastodon"], "ab_change": "hashtags", "hashtags": "#a"}, "Tick just one"),
    ({"ab_change": "photo"}, "Attach a photo first"),
    ({"ab_change": "link"}, "Add the link first"),
    ({"ab_change": "hashtags"}, "Add the hashtags first"),
    ({"ab_change": "thread"}, "Make it a thread first"),
    ({"ab_change": "wording"}, "Write version B"),
    ({"ab_change": "wording", "ab_text": BASE["custom_text"]}, "same as A"),
    ({"ab_change": "nonsense"}, "Pick what the test changes"),
    ({"ab_change": "hashtags", "hashtags": "#a", "recurrence": "0 9 * * *"}, "cannot repeat"),
])
async def test_a_test_that_cannot_be_made_is_refused_plainly(client, session, extra, message):
    answer = await client.post("/compose", data={**BASE, **extra})
    assert answer.status_code == 303 and "error" in answer.headers["location"]
    assert message.lower() in answer.headers["location"].replace("+", " ").lower()
    await session.rollback()
    assert (await session.execute(select(ScheduledPost))).scalars().all() == []
    assert (await session.execute(select(PostTest))).scalars().all() == []


async def test_a_refused_photo_test_leaves_no_files_behind(client, tmp_path):
    answer = await client.post("/compose", data={**BASE, "platforms": ["bluesky", "mastodon"], "ab_change": "photo"},
                               files=[_upload(tmp_path)])
    assert "error" in answer.headers["location"]
    assert list(settings.uploads_dir.glob("*")) == []


async def test_versions_never_share_a_photo_file(client, session, tmp_path):
    await client.post("/compose", data={**BASE, "ab_change": "hashtags", "hashtags": "#austin"},
                      files=[_upload(tmp_path)])
    _test, posts = await _test_and_posts(session)
    (a_photo,), (b_photo,) = posts["A"].options["image_paths"], posts["B"].options["image_paths"]
    assert a_photo != b_photo and Path(a_photo).is_file() and Path(b_photo).is_file()
    assert "hashtags" not in posts["A"].options and posts["B"].options["hashtags"]


async def test_a_third_running_test_on_a_platform_is_refused(client, session):
    for _ in range(2):
        await client.post("/compose", data={**BASE, "ab_change": "hashtags", "hashtags": "#a"})
    answer = await client.post("/compose", data={**BASE, "ab_change": "hashtags", "hashtags": "#a"})
    assert "already+has+2+tests+running" in answer.headers["location"]


def test_link_placement_puts_b_in_the_post_and_a_where_the_platform_would():
    a, b = ab_variants.make_pair("link_placement", "facebook", custom_text="x",
                                 options={"links": ["https://e.com"]}, platform_options={})
    assert b.platform_options["link_placement"] == "post" and a.platform_options["link_placement"] == "comment"
    a, b = ab_variants.make_pair("link_placement", "bluesky", custom_text="x",
                                 options={"links": ["https://e.com"]}, platform_options={})
    assert a.platform_options["link_placement"] == "card"
    with pytest.raises(ab_tests.TestError, match="only puts a link in the post"):
        ab_variants.make_pair("link_placement", "reddit", custom_text="x",
                              options={"links": ["https://e.com"]}, platform_options={})


def test_a_thread_test_needs_words_that_fit_one_post():
    thread = {"parts": ["word " * 40, "more " * 40], "numbered": False}
    a, b = ab_variants.make_pair("thread", "mastodon", custom_text="joined", options={"thread": thread},
                                 platform_options={})
    assert "thread" not in a.options and a.custom_text.startswith("word")
    with pytest.raises(ab_tests.TestError, match="too long"):
        ab_variants.make_pair("thread", "bluesky", custom_text="joined", options={"thread": thread},
                              platform_options={})


async def test_compose_offers_the_button(client):
    html = (await client.get("/compose")).text
    assert 'name="ab_test"' in html and 'name="ab_change"' in html and "Make A/B test" in html
