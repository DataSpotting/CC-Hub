"""Seeing, editing, duplicating, moving and deleting scheduled posts."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import PostLog, ScheduledPost
from hub.posting.timeutils import format_local_input, utcnow


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


@pytest.fixture
def registered(monkeypatch):
    """The scheduler's register/unregister calls, recorded instead of run."""
    from hub.posting.services.scheduler_service import scheduler_service

    calls: dict[str, list] = {"register": [], "unregister": []}
    monkeypatch.setattr(
        scheduler_service, "register", lambda pid, when: calls["register"].append((pid, when))
    )
    monkeypatch.setattr(
        scheduler_service, "unregister", lambda pid: calls["unregister"].append(pid)
    )
    return calls


@pytest_asyncio.fixture
async def client(engine, monkeypatch, registered):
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
    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def _photo(path: Path) -> str:
    Image.new("RGB", (400, 300), (40, 90, 160)).save(path, "JPEG")
    return str(path)


def _later(hours: float = 48) -> str:
    return format_local_input(utcnow() + timedelta(hours=hours))


async def _post(session, **fields) -> ScheduledPost:
    values = {
        "content_type": "custom_text",
        "custom_text": "Original words",
        "platforms": {"bluesky": {}},
        "scheduled_time": utcnow() + timedelta(days=1),
        "status": "pending",
    }
    values.update(fields)
    post = ScheduledPost(**values)
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def _reload(session, post_id) -> ScheduledPost | None:
    await session.rollback()
    return await session.get(ScheduledPost, post_id, populate_existing=True)


# --- Pages -------------------------------------------------------------------


async def test_the_scheduled_page_lists_every_pending_post(client, session):
    for i in range(30):
        await _post(session, custom_text=f"Pending number {i:02d}")
    await _post(session, custom_text="Already out", status="posted")

    html = (await client.get("/posts")).text
    assert html.count("Pending number") == 30, "the dashboard caps at 25; this must not"
    assert "Already out" not in html
    assert 'href="/posts/' in html and "/edit" in html


async def test_the_scheduled_page_filters_by_platform_and_type(client, session):
    await _post(session, custom_text="To Mastodon", platforms={"mastodon": {}})
    await _post(session, custom_text="To Bluesky")
    await _post(session, content_type="quote", custom_text=None)

    html = (await client.get("/posts", params={"platform": "mastodon"})).text
    assert "To Mastodon" in html and "To Bluesky" not in html

    html = (await client.get("/posts", params={"content_type": "quote"})).text
    assert "rotation" in html and "To Bluesky" not in html


async def test_the_edit_page_is_filled_in_from_the_post(client, session):
    post = await _post(
        session,
        custom_text="Words to change",
        custom_headline="My Reddit title",
        platforms={"reddit": {"subreddit": "quotes"}},
    )
    html = (await client.get(f"/posts/{post.id}/edit")).text
    assert "Words to change" in html
    assert 'value="My Reddit title"' in html
    assert 'value="quotes"' in html
    assert 'value="reddit"' in html and "checked" in html


async def test_a_finished_post_shows_no_form_but_offers_a_copy(client, session):
    post = await _post(session, status="posted")
    html = (await client.get(f"/posts/{post.id}/edit")).text
    assert "can no longer be changed" in html
    assert 'id="post-form"' not in html
    assert f"/posts/{post.id}/duplicate" in html


# --- Editing -----------------------------------------------------------------


async def test_an_edit_changes_the_post_and_moves_its_job(client, session, registered):
    post = await _post(session)
    when = _later(72)

    response = await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": when,
            "platforms": ["bluesky", "mastodon"],
            "custom_text": "New words",
        },
    )
    assert response.status_code == 303
    assert "saved" in response.headers["location"]

    post = await _reload(session, post.id)
    assert post.custom_text == "New words"
    assert set(post.platforms) == {"bluesky", "mastodon"}
    assert format_local_input(post.scheduled_time) == when
    assert registered["register"] == [(post.id, post.scheduled_time)]


async def test_an_edit_refuses_a_time_already_past(client, session):
    post = await _post(session)
    response = await client.post(
        f"/posts/{post.id}/edit",
        data={"scheduled_time": _later(-3), "platforms": "bluesky", "custom_text": "x"},
    )
    assert "already+passed" in response.headers["location"] or "already%20passed" in response.headers["location"]
    assert (await _reload(session, post.id)).custom_text == "Original words"


async def test_an_edit_is_not_saved_once_the_scheduler_has_taken_the_post(
    client, session, registered
):
    """The claim is a conditional UPDATE from pending; an edit that lands after
    it must not change what is already being sent."""
    post = await _post(session)
    post.status = "processing"
    await session.commit()

    response = await client.post(
        f"/posts/{post.id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "Too late"},
    )
    assert response.status_code == 303
    post = await _reload(session, post.id)
    assert post.custom_text == "Original words"
    assert registered["register"] == []


async def test_the_quote_schedule_is_left_to_the_automation_page(client, session, registered):
    post = await _post(
        session,
        content_type="quote",
        custom_text=None,
        recurrence="@slots 09:00",
        options={"automation": True},
    )
    html = (await client.get(f"/posts/{post.id}/edit")).text
    assert "Automation page" in html and 'id="post-form"' not in html

    await client.post(
        f"/posts/{post.id}/edit",
        data={"scheduled_time": _later(), "platforms": "mastodon", "cooldown_days": "1"},
    )
    post = await _reload(session, post.id)
    assert set(post.platforms) == {"bluesky"}
    assert registered["register"] == []


async def _curator_post(session, media=None, **fields) -> ScheduledPost:
    options = {"link": "https://example.com/story", "hashtags": ["News"], "topic": "News"}
    if media is not None:
        options["image_paths"] = [_photo(media / "uploads" / "story.jpg")]
    values = {
        "source": "news_curator",
        "content_type": "news_link",
        "external_ref": "key-123",
        "custom_text": "Approved words",
        "options": options,
    }
    values.update(fields)
    return await _post(session, **values)


async def test_a_curator_posts_words_and_platforms_can_change_but_not_its_story(
    client, session, media, registered
):
    """The wording is the operator's to change; the link and photos are the story's."""
    post = await _curator_post(session, media)
    post_id, photos = post.id, list(post.options["image_paths"])
    when = _later(30)
    response = await client.post(
        f"/posts/{post_id}/edit",
        data={
            "scheduled_time": when,
            "platforms": ["bluesky", "mastodon"],
            "custom_text": "Reworded on the droplet",
            "custom_headline": "New title",
            "link": "https://example.com/other",
            "recurrence": "@slots 09:00",
            "keep_images": [],
        },
    )
    assert "saved" in response.headers["location"], response.headers["location"]

    post = await _reload(session, post_id)
    assert post.custom_text == "Reworded on the droplet"
    assert post.custom_headline == "New title"
    assert set(post.platforms) == {"bluesky", "mastodon"}
    assert post.options["link"] == "https://example.com/story"
    assert post.options["image_paths"] == photos, "unticked boxes cannot drop the story's photos"
    assert post.options["hashtags"] == ["News"]
    assert post.recurrence is None, "the curator tracks one post per story"
    assert post.options["edited_at"]
    assert format_local_input(post.scheduled_time) == when


async def test_a_curator_edit_any_platform_would_refuse_is_not_saved(client, session):
    post = await _curator_post(session)
    post_id = post.id
    response = await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "x" * 400},
    )
    assert "Not+saved" in response.headers["location"] or "Not%20saved" in response.headers["location"]
    post = await _reload(session, post_id)
    assert post.custom_text == "Approved words"
    assert "edited_at" not in post.options


async def test_a_curator_post_check_uses_its_own_link_and_photos(client, session, media):
    post = await _curator_post(session, media)
    response = await client.post(
        f"/api/posts/{post.id}/check",
        data={"platforms": "mastodon", "custom_text": "Story", "link": "https://evil.example"},
    )
    verdict = response.json()["platforms"]["mastodon"]
    assert "https://example.com/story" in verdict["text"]
    assert "evil" not in verdict["text"]


async def test_the_curator_reads_back_the_edited_wording(client, session, monkeypatch):
    from hub.posting.config import settings as app_settings

    monkeypatch.setattr(app_settings, "curator_api_token", "tok")
    post = await _curator_post(session)
    post_id = post.id
    headers = {"Authorization": "Bearer tok"}

    before = (await client.get("/api/curator/posts", params={"ids": post_id}, headers=headers)).json()
    assert before["posts"][0]["content"]["edited_at"] is None

    await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "mastodon", "custom_text": "Final words"},
    )
    after = (await client.get("/api/curator/posts", params={"ids": post_id}, headers=headers)).json()
    content = after["posts"][0]["content"]
    assert content["text"] == "Final words"
    assert content["platforms"] == {"mastodon": {}}
    assert content["edited_at"]


async def test_a_news_link_edit_keeps_the_curator_options_it_does_not_show(client, session):
    post = await _post(
        session,
        content_type="news_link",
        options={"link": "https://example.com/a", "hashtags": ["News"], "topic": "News"},
    )
    await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": _later(),
            "platforms": "bluesky",
            "custom_text": "Story",
            "link": "https://example.com/b",
        },
    )
    post = await _reload(session, post.id)
    assert post.options == {"link": "https://example.com/b", "hashtags": ["News"], "topic": "News"}


async def test_a_news_link_needs_a_web_link(client, session):
    post = await _post(session, content_type="news_link", options={"link": "https://example.com/a"})
    await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": _later(),
            "platforms": "bluesky",
            "custom_text": "Story",
            "link": "javascript:alert(1)",
        },
    )
    assert (await _reload(session, post.id)).options["link"] == "https://example.com/a"


async def test_an_image_edit_keeps_ticked_photos_and_drops_the_rest(client, session, media):
    first = _photo(media / "uploads" / "one.jpg")
    second = _photo(media / "uploads" / "two.jpg")
    post = await _post(
        session, content_type="image", custom_text=None, options={"image_paths": [first, second]}
    )
    # A copy from an earlier, failed attempt: it names photo one at position 0.
    from hub.posting.services.content_builder import public_image_path

    stale = public_image_path(post.id, 0)
    _photo(stale)

    await client.post(
        f"/posts/{post.id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "keep_images": "1"},
    )
    post = await _reload(session, post.id)
    assert post.options["image_paths"] == [second]
    assert not Path(first).exists(), "a dropped photo of a one-off post is deleted"
    assert Path(second).exists()
    assert not stale.exists(), "a stale copy would send the wrong photo"


async def test_an_image_post_cannot_lose_its_last_photo(client, session, media):
    only = _photo(media / "uploads" / "only.jpg")
    post = await _post(session, content_type="image", custom_text=None, options={"image_paths": [only]})
    await client.post(
        f"/posts/{post.id}/edit", data={"scheduled_time": _later(), "platforms": "bluesky"}
    )
    post = await _reload(session, post.id)
    assert post.options["image_paths"] == [only]
    assert Path(only).exists()


async def test_keep_images_cannot_name_a_path(client, session, media):
    only = _photo(media / "uploads" / "only.jpg")
    post = await _post(session, options={"image_paths": [only]})
    await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": _later(),
            "platforms": "bluesky",
            "custom_text": "x",
            "keep_images": ["/etc/passwd", "7", "0"],
        },
    )
    assert (await _reload(session, post.id)).options["image_paths"] == [only]


async def test_an_edit_can_add_a_photo(client, session, media):
    post = await _post(session)
    path = media / "new.jpg"
    _photo(path)
    with path.open("rb") as handle:
        await client.post(
            f"/posts/{post.id}/edit",
            data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "With a photo"},
            files={"images": ("new.jpg", handle, "image/jpeg")},
        )
    post = await _reload(session, post.id)
    (saved,) = post.options["image_paths"]
    assert Path(saved).parent == settings.uploads_dir
    assert Path(saved).is_file()


async def test_a_recurring_series_edit_keeps_dropped_photos_for_earlier_rows(
    client, session, media
):
    photo = _photo(media / "uploads" / "series.jpg")
    post = await _post(session, recurrence="@slots 09:00", options={"image_paths": [photo]})
    await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": _later(),
            "platforms": "bluesky",
            "custom_text": "x",
            "recurrence": "@slots 09:00",
        },
    )
    post = await _reload(session, post.id)
    assert "image_paths" not in (post.options or {})
    assert Path(photo).exists()


async def test_an_edit_rejects_a_bad_recurrence(client, session):
    post = await _post(session)
    await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": _later(),
            "platforms": "bluesky",
            "custom_text": "Changed",
            "recurrence": "every so often",
        },
    )
    post = await _reload(session, post.id)
    assert post.recurrence is None and post.custom_text == "Original words"


async def test_a_quote_edit_sets_author_quote_and_cooldown(client, session, quotes, author):
    post = await _post(session, content_type="quote", custom_text=None)
    await client.post(
        f"/posts/{post.id}/edit",
        data={
            "scheduled_time": _later(),
            "platforms": "bluesky",
            "author_id": str(author.id),
            "quote_id": str(quotes[0].id),
            "cooldown_days": "30",
        },
    )
    post = await _reload(session, post.id)
    assert post.options["author_id"] == author.id
    assert post.quote_id == quotes[0].id
    assert post.cooldown_days == 30


async def test_a_quote_edit_refuses_a_quote_that_does_not_exist(client, session):
    post = await _post(session, content_type="quote", custom_text=None)
    response = await client.post(
        f"/posts/{post.id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "quote_id": "999999", "cooldown_days": "1"},
    )
    assert "999999" in response.headers["location"]
    assert (await _reload(session, post.id)).quote_id is None


# --- Duplicating -------------------------------------------------------------


async def test_a_copy_is_a_new_post_and_the_original_is_untouched(client, session, registered):
    original = await _post(session, status="posted", posted_at=utcnow())
    response = await client.post(
        f"/posts/{original.id}/duplicate",
        data={"scheduled_time": _later(), "platforms": "mastodon", "custom_text": "Again"},
    )
    assert response.status_code == 303

    original_id = original.id
    await session.rollback()
    copy = (
        await session.execute(select(ScheduledPost).where(ScheduledPost.id != original_id))
    ).scalar_one()
    assert copy.status == "pending" and copy.custom_text == "Again"
    assert registered["register"] == [(copy.id, copy.scheduled_time)]
    assert (await _reload(session, original_id)).custom_text == "Original words"


async def test_a_copy_has_its_own_photos(client, session, media):
    photo = _photo(media / "uploads" / "shared.jpg")
    original = await _post(session, options={"image_paths": [photo]})
    original_id = original.id
    response = await client.post(
        f"/posts/{original_id}/duplicate",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "x", "keep_images": "0"},
    )
    assert "scheduled" in response.headers["location"], response.headers["location"]
    await session.rollback()
    copy = (
        await session.execute(select(ScheduledPost).where(ScheduledPost.id != original_id))
    ).scalar_one()
    (copied,) = copy.options["image_paths"]
    assert copied != photo
    assert Path(copied).read_bytes() == Path(photo).read_bytes()


async def test_a_copy_of_the_quote_schedule_or_a_curator_post_is_the_operators_own(
    client, session
):
    head = await _post(
        session, content_type="quote", custom_text=None, recurrence="@slots 09:00",
        options={"automation": True, "image_preset": "square"}, source="recurring_quote",
    )
    story = await _post(
        session, source="news_curator", content_type="news_link", external_ref="key-9",
        options={"link": "https://example.com/s"},
    )
    for post, extra in (
        (head, {"cooldown_days": "5"}),
        (story, {"custom_text": "Mine now", "link": "https://example.com/s"}),
    ):
        response = await client.post(
            f"/posts/{post.id}/duplicate",
            data={"scheduled_time": _later(), "platforms": "bluesky", **extra},
        )
        assert "scheduled" in response.headers["location"], response.headers["location"]
    ids = [head.id, story.id]
    await session.rollback()
    copies = (
        await session.execute(
            select(ScheduledPost).where(ScheduledPost.id.not_in(ids))
        )
    ).scalars().all()
    assert len(copies) == 2
    for copy in copies:
        assert copy.source == "manual"
        assert copy.external_ref is None
        assert "automation" not in (copy.options or {})
    assert {c.custom_text for c in copies} == {None, "Mine now"}


async def test_a_copy_of_a_sent_image_post_says_its_photos_are_gone(client, session):
    original = await _post(session, content_type="image", custom_text=None, status="posted", options=None)
    response = await client.post(
        f"/posts/{original.id}/duplicate",
        data={"scheduled_time": _later(), "platforms": "bluesky"},
    )
    assert "image" in response.headers["location"]
    await session.rollback()
    count = (await session.execute(select(ScheduledPost))).scalars().all()
    assert len(count) == 1


# --- Bulk actions ------------------------------------------------------------


async def test_bulk_delete_cancels_and_skips_the_quote_schedule(client, session, registered):
    plain = await _post(session)
    head = await _post(
        session, content_type="quote", custom_text=None, recurrence="@slots 09:00",
        options={"automation": True},
    )
    done = await _post(session, status="posted")

    plain_id, head_id, done_id = plain.id, head.id, done.id

    response = await client.post(
        "/api/posts/bulk", data={"action": "cancel", "ids": [plain_id, head_id, done_id]}
    )
    body = response.json()
    assert body["done"] == [plain_id]
    assert set(body["skipped"]) == {str(head_id), str(done_id)}
    assert (await _reload(session, plain_id)).status == "cancelled"
    assert (await _reload(session, head_id)).status == "pending"
    assert registered["unregister"] == [plain_id]


async def test_bulk_move_shifts_times_and_their_jobs(client, session, registered):
    a = await _post(session)
    b = await _post(session)
    before = {a.id: a.scheduled_time, b.id: b.scheduled_time}

    response = await client.post(
        "/api/posts/bulk", data={"action": "shift", "ids": list(before), "amount": "2", "unit": "hours"}
    )
    assert response.json()["done"] == list(before)
    for post_id, old in before.items():
        moved = await _reload(session, post_id)
        assert moved.scheduled_time == old + timedelta(hours=2)
    assert {pid for pid, _ in registered["register"]} == set(before)


async def test_bulk_move_will_not_move_a_post_into_the_past(client, session):
    post = await _post(session, scheduled_time=utcnow() + timedelta(hours=1))
    response = await client.post(
        "/api/posts/bulk", data={"action": "shift", "ids": [post.id], "amount": "-3", "unit": "hours"}
    )
    assert str(post.id) in response.json()["skipped"]


# --- Removing ----------------------------------------------------------------


async def test_only_a_cancelled_never_sent_post_can_be_removed(client, session):
    pending = await _post(session)
    cancelled = await _post(session, status="cancelled")
    half_sent = await _post(session, status="cancelled")
    session.add(PostLog(post_id=half_sent.id, platform="bluesky", status="success"))
    story = await _post(session, status="cancelled", source="news_curator", external_ref="k1",
                        content_type="news_link")
    await session.commit()

    assert (await client.post(f"/api/posts/{pending.id}/delete")).status_code == 400
    assert (await client.post(f"/api/posts/{half_sent.id}/delete")).status_code == 400
    assert (await client.post(f"/api/posts/{story.id}/delete")).status_code == 400
    assert (await client.post(f"/api/posts/{cancelled.id}/delete")).status_code == 200

    assert await _reload(session, cancelled.id) is None
    assert await _reload(session, half_sent.id) is not None


# --- Checking ----------------------------------------------------------------


async def test_check_shows_what_each_platform_would_get(client, session):
    post = await _post(session)
    response = await client.post(
        f"/api/posts/{post.id}/check",
        data={"platforms": ["bluesky", "mastodon"], "custom_text": "x" * 400},
    )
    verdicts = response.json()["platforms"]
    assert verdicts["bluesky"]["ok"] is False, "400 characters is over Bluesky's 300"
    assert verdicts["mastodon"]["ok"] is True
    assert verdicts["mastodon"]["text"] == "x" * 400


async def test_check_says_a_quote_has_no_text_yet(client, session):
    post = await _post(session, content_type="quote", custom_text=None)
    response = await client.post(f"/api/posts/{post.id}/check", data={"platforms": "bluesky"})
    assert response.status_code == 400


async def test_the_edit_pages_jump_links_land_and_ids_are_unique(client, session):
    import re
    from collections import Counter

    text_post = await _post(session)
    quote_post = await _post(session, content_type="quote", custom_text=None)
    for path in (
        f"/posts/{text_post.id}/edit",
        f"/posts/{text_post.id}/duplicate",
        f"/posts/{quote_post.id}/edit",
    ):
        html = (await client.get(path)).text
        nav = html[html.index('class="subnav"'):]
        nav = nav[: nav.index("</nav>")]
        for anchor in re.findall(r'href="#([^"]+)"', nav):
            assert f'id="{anchor}"' in html, f"{path} jumps to missing #{anchor}"
        repeated = [i for i, n in Counter(re.findall(r'\sid="([^"]+)"', html)).items() if n > 1]
        assert not repeated, f"{path} repeats ids {repeated}"


async def test_an_edit_whose_photos_changed_meanwhile_is_refused(client, session, media, monkeypatch):
    """The kept photos are positions in the list read before the lock. If
    another save reordered it in between, those positions name other photos --
    so the save is refused rather than keeping the wrong ones."""
    from hub.posting.database import SessionLocal
    from hub.posting.routes import post_edit

    first = _photo(media / "uploads" / "one.jpg")
    second = _photo(media / "uploads" / "two.jpg")
    post = await _post(session, options={"image_paths": [first, second]})
    post_id = post.id

    real_check = post_edit._check_quote

    async def another_save_lands(db, quote_id):
        async with SessionLocal() as other:
            row = await other.get(ScheduledPost, post_id)
            row.options = {"image_paths": [second, first]}
            await other.commit()
        await real_check(db, quote_id)

    monkeypatch.setattr(post_edit, "_check_quote", another_save_lands)
    response = await client.post(
        f"/posts/{post_id}/edit",
        data={"scheduled_time": _later(), "platforms": "bluesky", "custom_text": "x", "keep_images": "0"},
    )
    assert "changed+while+you+were+editing" in response.headers["location"].replace("%20", "+")
    assert (await _reload(session, post_id)).options["image_paths"] == [second, first]
