"""The news curator's hand-off (``services/curator_handoff``), and where a post's link ends up.

Posting runs through the real registry under DRY_RUN (set by conftest), so
each platform's own validate() and character counting apply -- Bluesky's
graphemes, Mastodon's 23-character links -- exactly as they would live.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hub.posting.config import settings
from hub.posting.models import PostLog, PublishedPost, ScheduledPost
from hub.posting.services import curator_handoff, posting_service
from hub.posting.services.platforms import facebook, threads
from hub.posting.services.platforms.base import PlatformError, PostContent, PostResult
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter
from hub.posting.timeutils import utcnow

LINK = "https://www.reuters.com/markets/us/fed-holds-rates-steady-2026-09-30/"
DEFAULTS = {
    "bluesky": {},
    "mastodon": {},
    "facebook": {"link_placement": "comment"},
    "threads": {"link_placement": "comment"},
}


class Reply:
    """A hand-off's outcome, named by the status codes the HTTP API answered with (201 made,
    200 a repeat or a check, 422 refused, 409 already gone, 404 no such post), so the cases
    written against ``/api/curator/*`` read as they did."""

    def __init__(self, status_code: int, body: dict) -> None:
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body, default=str)

    def json(self) -> dict:
        return self._body


STATUS = {"invalid": 422, "conflict": 409, "not_found": 404}


class Handoff:
    """Posting's hand-off functions as the curator calls them: one session per call."""

    def __init__(self, maker) -> None:
        self.maker = maker

    async def _call(self, fn, *args, ok=200) -> Reply:
        async with self.maker() as db:
            try:
                answer = await fn(db, *args)
            except curator_handoff.HandoffRefused as exc:
                return Reply(STATUS[exc.kind], {"error": str(exc), "platforms": exc.platforms,
                                               "unknown_images": exc.unknown_images})
        return Reply(ok, answer)

    async def platforms(self) -> Reply:
        return await self._call(curator_handoff.platforms)

    async def post(self, payload: dict) -> Reply:
        async with self.maker() as db:
            try:
                answer = await curator_handoff.hand_over(db, payload)
            except curator_handoff.HandoffRefused as exc:
                return Reply(422, {"error": str(exc), "platforms": exc.platforms,
                                   "unknown_images": exc.unknown_images})
        made = "duplicate" not in answer and "ok" not in answer
        return Reply(201 if made else 200, answer)

    async def statuses(self, ids) -> Reply:
        wanted = [int(i) for i in str(ids).split(",") if i.strip().isdigit()]
        async def listed(db):
            return {"posts": await curator_handoff.statuses(db, wanted)}
        return await self._call(listed)

    async def reschedule(self, post_id: int, body: dict) -> Reply:
        when = TypeAdapter(datetime).validate_python(body["scheduled_time"])
        return await self._call(curator_handoff.reschedule, post_id, when)

    async def cancel(self, post_id: int) -> Reply:
        return await self._call(curator_handoff.cancel, post_id)

    async def store(self, data: bytes, content_type: str, folder: Path) -> Reply:
        source = folder / f"{uuid.uuid4().hex}.img"
        source.write_bytes(data)
        try:
            return Reply(201, {"media_id": await curator_handoff.store_photo(source, content_type)})
        except curator_handoff.HandoffRefused as exc:
            return Reply(422, {"error": str(exc)})


@pytest_asyncio.fixture
async def handoff(engine):
    return Handoff(async_sessionmaker(bind=engine, expire_on_commit=False))


@pytest.fixture
def registered(monkeypatch):
    """Record scheduler registrations instead of scheduling anything."""

    calls = {"register": [], "unregister": []}
    monkeypatch.setattr(
        curator_handoff.scheduler_service,
        "register",
        lambda post_id, when: calls["register"].append(post_id),
    )
    monkeypatch.setattr(
        curator_handoff.scheduler_service,
        "unregister",
        lambda post_id: calls["unregister"].append(post_id),
    )
    return calls


def body(**overrides):
    data = {
        "idempotency_key": uuid.uuid4().hex,
        "text": "The Fed held rates steady on Wednesday, according to Reuters.",
        "link": LINK,
        "headline": "Fed holds rates",
        "hashtags": ["Economy", "FederalReserve"],
        "topic": "Economy",
        "platforms": DEFAULTS,
        "source": "Reuters",
    }
    data.update(overrides)
    return data


async def test_platforms_lists_link_placement(handoff):
    response = await handoff.platforms()
    assert response.status_code == 200
    by_name = {p["name"]: p for p in response.json()["platforms"]}
    assert by_name["facebook"]["link_placement"] == "comment"
    assert by_name["threads"]["link_placement"] == "comment"
    assert by_name["bluesky"]["link_placement"] == "card"
    assert by_name["bluesky"]["max_text_length"] == 300


# --- creating posts ---


async def test_validate_only_writes_nothing(handoff, session, registered):
    response = await handoff.post(body(validate_only=True))
    assert response.status_code == 200
    verdicts = response.json()["platforms"]
    assert all(v["ok"] for v in verdicts.values())
    assert verdicts["facebook"]["link_placement"] == "comment"
    assert verdicts["bluesky"]["link_placement"] == "card"
    await session.rollback()
    assert (await session.scalars(select(ScheduledPost))).all() == []
    assert registered["register"] == []


async def test_a_post_is_created_and_scheduled_now(handoff, session, registered):
    response = await handoff.post(body())
    assert response.status_code == 201, response.text
    post_id = response.json()["id"]
    await session.rollback()
    post = await session.get(ScheduledPost, post_id)
    assert post.source == "news_curator"
    assert post.content_type == "news_link"
    # The link is kept apart from the text; each platform places it at send time.
    assert LINK not in post.custom_text
    assert post.options["link"] == LINK
    assert post.options["hashtags"] == ["Economy", "FederalReserve"]
    assert post.options["topic"] == "Economy"
    assert post.options["news"] == {"link": LINK, "source": "Reuters"}
    assert registered["register"] == [post_id]


async def test_the_same_key_twice_makes_one_post(handoff, session, registered):
    payload = body()
    first = await handoff.post(payload)
    second = await handoff.post(payload)
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["id"] == first.json()["id"]
    await session.rollback()
    assert len((await session.scalars(select(ScheduledPost))).all()) == 1
    assert registered["register"] == [first.json()["id"]]


async def test_too_long_for_bluesky_names_bluesky_only(handoff, session, registered):
    # 310 characters: over Bluesky's 300 by the text alone (its link is a
    # card, costing nothing). Facebook and Threads have room to spare.
    text = "According to Reuters, " + "x" * 288
    response = await handoff.post(body(text=text, hashtags=[]))
    assert response.status_code == 422
    verdicts = response.json()["platforms"]
    assert verdicts["bluesky"]["ok"] is False
    assert "300" in verdicts["bluesky"]["error"]
    assert verdicts["facebook"]["ok"] is True
    assert verdicts["threads"]["ok"] is True
    await session.rollback()
    assert (await session.scalars(select(ScheduledPost))).all() == []


async def test_mastodon_counts_the_link_as_23(handoff):
    long_link = "https://example.com/" + "a" * 200
    text = "y" * 470  # + blank line + 23 for the link = 495
    response = await handoff.post(body(text=text, link=long_link, hashtags=[], platforms={"mastodon": {}},
                  validate_only=True))
    verdict = response.json()["platforms"]["mastodon"]
    assert verdict["ok"] is True
    assert verdict["length"] == 495


@pytest.mark.parametrize("link", ["javascript:alert(1)", "ftp://example.com/x", "not a link"])
async def test_a_non_web_link_is_refused(handoff, registered, link):
    response = await handoff.post(body(link=link))
    assert response.status_code == 422
    assert registered["register"] == []


async def test_an_unknown_platform_is_refused(handoff, registered):
    response = await handoff.post(body(platforms={"myspace": {}}))
    assert response.status_code == 422
    assert "myspace" in response.json()["platforms"]


async def test_an_unconfigured_platform_is_refused_when_live(handoff, monkeypatch, registered):
    # Live, a platform with no credentials would quietly become a dry run and
    # the curator would think it posted.
    monkeypatch.setattr(settings, "dry_run", False)
    response = await handoff.post(body(platforms={"bluesky": {}}))
    assert response.status_code == 422
    assert "credentials" in response.json()["platforms"]["bluesky"]["error"]


# --- link placement when sending ---


def _content(**overrides):
    values = {"text": "The Fed held rates, according to Reuters.", "link": LINK}
    values.update(overrides)
    return PostContent(**values)


def test_link_goes_in_a_card_for_bluesky():
    adapter = DryRunAdapter(BlueskyAdapter({}))
    shaped = posting_service.shape_for_platform(_content(), adapter, {})
    assert shaped.link_placement == "card"
    assert shaped.content.card_link == LINK
    assert LINK not in shaped.content.text


def test_link_placement_post_keeps_the_link_in_bluesky_text():
    adapter = DryRunAdapter(BlueskyAdapter({}))
    shaped = posting_service.shape_for_platform(_content(), adapter, {"link_placement": "post"})
    assert shaped.link_placement == "post"
    assert shaped.content.text.endswith(f"\n\n{LINK}")


def test_link_is_held_back_for_a_facebook_comment():
    shaped = posting_service.shape_for_platform(
        _content(), DryRunAdapter(FacebookAdapter({})), {}
    )
    assert shaped.link_placement == "comment"
    assert LINK not in shaped.content.text
    assert shaped.content.link is None  # so no link card is attached to the post


def test_link_placement_post_restores_the_in_text_link():
    shaped = posting_service.shape_for_platform(
        _content(), DryRunAdapter(ThreadsAdapter({})), {"link_placement": "post"}
    )
    assert shaped.link_placement == "post"
    assert LINK in shaped.content.text


def test_hashtags_are_fitted_after_the_link_is_placed():
    adapter = DryRunAdapter(BlueskyAdapter({}))
    from hub.posting.services.platforms.bluesky import short_label

    # Bluesky counts a link as its short label. Room for about one short tag.
    text = "z" * (300 - len(short_label(LINK)) - 2 - 12)
    shaped = posting_service.shape_for_platform(
        _content(text=text, hashtags=["Economy", "FederalReserve", "News"]), adapter,
        {"link_placement": "post"},
    )
    assert adapter.text_length(shaped.content.text) <= 300
    assert LINK in shaped.content.text
    assert shaped.tags_added == ["#Economy"]


def test_a_post_without_a_link_is_untouched():
    content = PostContent(text="A quote.")
    shaped = posting_service.shape_for_platform(content, DryRunAdapter(FacebookAdapter({})), {})
    assert shaped.link_placement is None
    assert shaped.content.text == "A quote."


# --- end to end through execute_post (dry run) ---


async def _news_post(session, platforms=None):
    post = ScheduledPost(
        source="news_curator",
        content_type="news_link",
        custom_text="The Fed held rates steady, according to Reuters.",
        platforms=platforms or DEFAULTS,
        options={
            "link": LINK,
            "hashtags": ["Economy", "FederalReserve"],
            "topic": "Economy",
            "news": {"link": LINK, "source": "Reuters"},
        },
        scheduled_time=utcnow(),
        status="processing",
        external_ref=uuid.uuid4().hex,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def _history(session, post_id):
    await session.rollback()
    rows = (
        await session.scalars(select(PublishedPost).where(PublishedPost.post_id == post_id))
    ).all()
    return {row.platform: row for row in rows}


async def test_a_news_post_places_its_link_per_platform(session):
    post = await _news_post(session)
    post_id = post.id
    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted", outcome.message

    rows = await _history(session, post_id)
    assert set(rows) == {"bluesky", "mastodon", "facebook", "threads"}
    assert LINK not in rows["bluesky"].text_sent  # in its card
    assert LINK in rows["mastodon"].text_sent
    assert LINK not in rows["facebook"].text_sent
    assert LINK not in rows["threads"].text_sent
    assert rows["facebook"].extra["link_comment"].startswith("ok")
    assert rows["threads"].extra["link_comment"].startswith("ok")
    assert "link_comment" not in (rows["bluesky"].extra or {})
    assert rows["facebook"].extra["news"] == {"link": LINK, "source": "Reuters"}
    # Hashtags where they are used; Threads gets the topic instead.
    assert "#Economy" in rows["bluesky"].text_sent
    assert "#" not in rows["threads"].text_sent
    assert rows["threads"].topic == "Economy"
    assert len(rows["bluesky"].text_sent) <= 300


async def test_a_failed_link_comment_never_fails_the_post(session, monkeypatch):
    async def refuse(self, result, link):
        raise PlatformError("(#200) Permissions error")

    monkeypatch.setattr(DryRunAdapter, "add_link_comment", refuse)
    post = await _news_post(session, platforms={"facebook": {}})
    post_id = post.id
    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted"

    rows = await _history(session, post_id)
    assert rows["facebook"].extra["link_comment"] == "failed: (#200) Permissions error"
    log = await session.scalar(
        select(PostLog).where(PostLog.post_id == post_id, PostLog.platform == "facebook")
    )
    assert log.status == "success"
    assert json.loads(log.response_json)["link_comment"].startswith("failed")


# --- status and cancel ---


async def test_status_reports_permalinks_and_comment_outcome(handoff, session):
    post = await _news_post(session)
    post_id = post.id
    await posting_service.execute_post(session, post)
    other = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="x",
        platforms={"bluesky": {}}, scheduled_time=utcnow(), status="pending",
    )
    session.add(other)
    await session.commit()
    other_id = other.id

    response = await handoff.statuses(f"{post_id},{other_id},junk")
    posts = response.json()["posts"]
    assert [p["id"] for p in posts] == [post_id]  # only curator posts
    platforms = posts[0]["platforms"]
    assert posts[0]["status"] == "posted"
    assert platforms["facebook"]["status"] == "success"
    assert platforms["facebook"]["external_id"].startswith("dryrun-")
    assert platforms["facebook"]["link_comment"].startswith("ok")


async def test_cancel_a_pending_curator_post(handoff, session, registered):
    created = await handoff.post(body())
    post_id = created.json()["id"]
    response = await handoff.cancel(post_id)
    assert response.json()["status"] == "cancelled"
    assert registered["unregister"] == [post_id]
    again = await handoff.cancel(post_id)
    assert again.status_code == 409


# --- the real Meta adapters, against a mocked Graph ---


def _graph(monkeypatch, module, handler, base):
    monkeypatch.setattr(
        module,
        "build_client",
        lambda: httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(handler)),
    )


def _form(request):
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


async def test_facebook_comments_with_the_link(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, _form(request)))
        return httpx.Response(200, json={"id": "1122_99_c1"})

    _graph(monkeypatch, facebook, handler, facebook.API_BASE)
    adapter = FacebookAdapter({"page_id": "1122", "page_access_token": "tok"})
    comment = await adapter.add_link_comment(PostResult(external_id="1122_99"), LINK)
    assert comment == "1122_99_c1"
    method, path, data = seen[0]
    assert method == "POST" and path.endswith("/1122_99/comments")
    assert data["message"] == LINK


async def test_facebook_text_post_without_a_link_sends_no_link_card(monkeypatch):
    seen = {}

    def handler(request):
        seen.update(_form(request))
        return httpx.Response(200, json={"id": "1122_5"})

    _graph(monkeypatch, facebook, handler, facebook.API_BASE)
    adapter = FacebookAdapter({"page_id": "1122", "page_access_token": "tok"})
    shaped = posting_service.shape_for_platform(_content(), adapter, {})
    await adapter.post(shaped.content, shaped.options)
    assert "link" not in seen
    assert LINK not in seen["message"]


async def test_threads_replies_with_the_link(monkeypatch):
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "container-1"})
        if request.url.path.endswith("/container-1"):
            return httpx.Response(200, json={"status": "FINISHED"})
        if request.url.path.endswith("/threads_publish"):
            return httpx.Response(200, json={"id": "reply-1"})
        return httpx.Response(404, json={})

    _graph(monkeypatch, threads, handler, threads.HOST)
    adapter = ThreadsAdapter({"access_token": "tok"})
    reply = await adapter.add_link_comment(PostResult(external_id="post-7"), LINK)
    assert reply == "reply-1"
    created = next(params for method, path, params in calls if path.endswith("/threads"))
    assert created["reply_to_id"] == "post-7"
    assert created["text"] == LINK
    assert created["media_type"] == "TEXT"


async def test_facebook_verify_warns_without_the_comment_permission(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/me/permissions"):
            return httpx.Response(200, json={"data": [
                {"permission": "pages_manage_posts", "status": "granted"},
            ]})
        return httpx.Response(200, json={"id": "1122", "name": "News Page"})

    _graph(monkeypatch, facebook, handler, facebook.API_BASE)
    result = await FacebookAdapter({"page_id": "1122", "page_access_token": "tok"}).verify()
    assert result.ok
    assert "pages_manage_engagement" in result.detail


# --- scheduling ---


def _iso(dt):
    return dt.replace(microsecond=0).isoformat()


async def test_a_post_can_be_scheduled_for_later(handoff, session, monkeypatch):
    from datetime import timedelta


    calls = []
    monkeypatch.setattr(curator_handoff.scheduler_service, "register",
                        lambda post_id, when: calls.append((post_id, when)))
    when = utcnow().replace(microsecond=0) + timedelta(hours=3)
    response = await handoff.post(body(scheduled_time=_iso(when) + "Z"))
    assert response.status_code == 201, response.text
    post_id = response.json()["id"]
    await session.rollback()
    post = await session.get(ScheduledPost, post_id)
    assert post.scheduled_time == when
    assert post.status == "pending"
    assert calls == [(post_id, when)]


async def test_an_aware_time_is_converted_to_utc(handoff, session, registered):
    from datetime import timedelta, timezone

    when_utc = utcnow().replace(microsecond=0) + timedelta(days=1)
    chicago = when_utc.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=-5)))
    response = await handoff.post(body(scheduled_time=chicago.isoformat()))
    post_id = response.json()["id"]
    await session.rollback()
    assert (await session.get(ScheduledPost, post_id)).scheduled_time == when_utc


async def test_no_time_means_now(handoff, session, registered):
    before = utcnow().replace(microsecond=0)
    response = await handoff.post(body())
    await session.rollback()
    post = await session.get(ScheduledPost, response.json()["id"])
    assert post.scheduled_time >= before
    assert post.scheduled_time <= utcnow()


async def test_a_past_time_is_refused(handoff, session, registered):
    from datetime import timedelta

    past = utcnow() - timedelta(hours=1)
    response = await handoff.post(body(scheduled_time=_iso(past)))
    assert response.status_code == 422
    assert "passed" in response.json()["error"]
    await session.rollback()
    assert (await session.scalars(select(ScheduledPost))).all() == []
    assert registered["register"] == []


async def test_a_time_more_than_a_year_away_is_refused(handoff, registered):
    from datetime import timedelta

    far = utcnow() + timedelta(days=400)
    response = await handoff.post(body(scheduled_time=_iso(far)))
    assert response.status_code == 422


async def test_a_duplicate_key_keeps_the_original_time(handoff, session, registered):
    from datetime import timedelta

    first_time = utcnow().replace(microsecond=0) + timedelta(hours=2)
    payload = body(scheduled_time=_iso(first_time))
    first = await handoff.post(payload)
    payload["scheduled_time"] = _iso(first_time + timedelta(hours=5))
    again = await handoff.post(payload)
    assert again.json()["duplicate"] is True
    await session.rollback()
    post = await session.get(ScheduledPost, first.json()["id"])
    assert post.scheduled_time == first_time


async def test_reschedule_moves_the_post_and_its_job(handoff, session, registered):
    from datetime import timedelta

    created = await handoff.post(body(
        scheduled_time=_iso(utcnow() + timedelta(hours=1))))
    post_id = created.json()["id"]
    new_time = utcnow().replace(microsecond=0) + timedelta(hours=6)
    response = await handoff.reschedule(post_id, {"scheduled_time": _iso(new_time)})
    assert response.status_code == 200, response.text
    assert response.json()["scheduled_time"] == new_time.isoformat()
    await session.rollback()
    assert (await session.get(ScheduledPost, post_id)).scheduled_time == new_time
    assert registered["register"] == [post_id, post_id]


async def test_reschedule_refuses_a_past_time_a_sent_post_and_other_posts(
    handoff, session, registered
):
    from datetime import timedelta

    created = await handoff.post(body())
    post_id = created.json()["id"]
    later = {"scheduled_time": _iso(utcnow() + timedelta(hours=2))}

    past = await handoff.reschedule(post_id, {"scheduled_time": _iso(utcnow() - timedelta(hours=2))})
    assert past.status_code == 422

    await session.rollback()
    post = await session.get(ScheduledPost, post_id)
    post.status = "posted"
    other = ScheduledPost(source="manual", content_type="custom_text", custom_text="x",
                          platforms={"bluesky": {}}, scheduled_time=utcnow(),
                          status="pending")
    session.add(other)
    await session.commit()
    other_id = other.id

    sent = await handoff.reschedule(post_id, later)
    assert sent.status_code == 409
    manual = await handoff.reschedule(other_id, later)
    assert manual.status_code == 404


# --- images ---


def _png_bytes() -> bytes:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def media_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    # Threads and Instagram fetch photos by URL, so they need a public one.
    monkeypatch.setattr(settings, "public_base_url", "https://posts.example.com")
    return tmp_path


async def _upload(handoff, data=None, content_type="image/png"):
    folder = settings.media_root / "curator-side"
    folder.mkdir(exist_ok=True)
    return await handoff.store(data if data is not None else _png_bytes(), content_type, folder)


async def test_media_upload_stores_an_image_and_names_it(handoff, media_root):
    response = await _upload(handoff)
    assert response.status_code == 201, response.text
    media_id = response.json()["media_id"]
    assert media_id.endswith(".png") and "/" not in media_id
    assert (settings.uploads_dir / media_id).is_file()


@pytest.mark.parametrize(
    ("data", "content_type"),
    [(b"not an image at all", "image/png"), (b"%PDF-1.4", "application/pdf")],
)
async def test_media_upload_refuses_what_is_not_an_image(handoff, media_root, data, content_type):
    response = await _upload(handoff, data, content_type)
    assert response.status_code == 422
    assert not any(settings.uploads_dir.glob("*"))


async def test_a_post_carries_its_uploaded_images(handoff, session, registered, media_root):
    media_id = (await _upload(handoff)).json()["media_id"]
    response = await handoff.post(body(images=[media_id]))
    assert response.status_code == 201, response.text
    await session.rollback()
    post = await session.get(ScheduledPost, response.json()["id"])
    assert post.options["image_paths"] == [str(settings.uploads_dir / media_id)]
    # The check's throwaway public copies are gone again.
    assert not list(settings.generated_dir.glob("curator-check-*"))


@pytest.mark.parametrize("media_id", ["missing.png", "../secrets.png", "/etc/passwd", ".hidden"])
async def test_unknown_or_pathlike_images_are_refused(handoff, session, registered, media_root,
                                                      media_id):
    response = await handoff.post(body(images=[media_id]))
    assert response.status_code == 422
    assert response.json()["unknown_images"] == [media_id]
    await session.rollback()
    assert (await session.scalars(select(ScheduledPost))).all() == []


async def test_more_images_than_bluesky_takes_are_trimmed_for_it(handoff, registered,
                                                                  media_root):
    ids = [(await _upload(handoff)).json()["media_id"] for _ in range(5)]
    response = await handoff.post(body(images=ids, validate_only=True))
    # As from Compose: each platform sends the first photos it has room for.
    assert all(v["ok"] for v in response.json()["platforms"].values()), response.text


async def test_platforms_report_their_image_limit(handoff):
    response = await handoff.platforms()
    by_name = {p["name"]: p for p in response.json()["platforms"]}
    assert by_name["bluesky"]["max_images"] == 4


async def test_platforms_report_bluesky_s_link_card(handoff):
    response = await handoff.platforms()
    by_name = {p["name"]: p for p in response.json()["platforms"]}
    assert by_name["bluesky"]["supports_link_card"] is True
    assert by_name["bluesky"]["link_placement"] == "card"
    assert by_name["mastodon"]["supports_link_card"] is False


# --- Commentary without a link, and threads ----------------------------------


LONG = " ".join(f"Sentence number {i} says a little more about the story." for i in range(1, 16))


async def test_a_post_without_a_link_is_a_curator_post_all_the_same(handoff, session, registered):
    response = await handoff.post(body(link=None, text="My own take on the Fed."))
    assert response.status_code == 201, response.text
    verdicts = response.json()["platforms"]
    assert all(v["ok"] and v["link_placement"] is None for v in verdicts.values())
    await session.rollback()
    post = await session.get(ScheduledPost, response.json()["id"])
    assert post.source == "news_curator" and "link" not in post.options
    assert post.options["news"] == {"link": None, "source": "Reuters"}

    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted", outcome.message
    rows = await _history(session, response.json()["id"])
    assert all("http" not in row.text_sent for row in rows.values())
    assert not any("link_comment" in (row.extra or {}) for row in rows.values())
    # An empty link is no link, not a refusal.
    response = await handoff.post(body(link=""))
    assert response.status_code == 201


async def test_a_thread_is_stored_and_split_where_platforms_thread(handoff, session, registered):
    parts = ["First, what happened. " * 6, "Then what I make of it. " * 6, "And what to watch. " * 6]
    response = await handoff.post(body(thread=parts, thread_numbered=True, validate_only=True))
    verdicts = response.json()["platforms"]
    assert all(v["ok"] for v in verdicts.values()), verdicts
    assert len(verdicts["bluesky"]["thread"]) == 3
    assert verdicts["bluesky"]["thread"][0].endswith("1/3")
    assert "thread" not in verdicts["facebook"]

    response = await handoff.post(body(thread=parts))
    await session.rollback()
    post = await session.get(ScheduledPost, response.json()["id"])
    assert post.options["thread"]["parts"] == [p.strip() for p in parts]
    assert post.custom_text == "\n\n".join(p.strip() for p in parts)

    listed = await handoff.statuses(post.id)
    (entry,) = listed.json()["posts"]
    assert entry["content"]["thread"] == [p.strip() for p in parts]


def _thread_content(**overrides) -> PostContent:
    data = {"text": LONG, "thread": [LONG], "link": LINK, "hashtags": ["Economy"]}
    data.update(overrides)
    return PostContent(**data)


def test_a_thread_s_link_goes_on_the_first_post_by_default():
    from hub.posting.services.platforms.mastodon import MastodonAdapter

    shaped = posting_service.shape_for_platform(_thread_content(), BlueskyAdapter({}), {})
    assert len(shaped.thread) > 1 and shaped.link_placement == "card"
    assert shaped.content.card_link == LINK
    assert all(LINK not in post for post in shaped.thread)

    mastodon = MastodonAdapter({})
    shaped = posting_service.shape_for_platform(_thread_content(text=LONG * 3, thread=[LONG * 3]), mastodon, {})
    assert shaped.link_placement == "post" and LINK in shaped.thread[0]
    assert all(mastodon.text_length(post) <= mastodon.max_text_length for post in shaped.thread)


def test_a_thread_s_link_can_close_it_instead():
    adapter = BlueskyAdapter({})
    shaped = posting_service.shape_for_platform(_thread_content(thread_link_last=True), adapter, {})
    assert shaped.link_placement == "thread_last"
    assert shaped.content.card_link is None and shaped.content.link is None
    assert LINK in shaped.thread[-1] and LINK not in shaped.thread[0]
    assert shaped.thread[-1].rstrip().endswith("#Economy")
    assert all(adapter.text_length(post) <= 300 for post in shaped.thread)

    # One post on this platform: the link goes wherever it usually would.
    short = _thread_content(text="Short.", thread=["Short."], thread_link_last=True)
    shaped = posting_service.shape_for_platform(short, adapter, {})
    assert shaped.thread == [] and shaped.link_placement == "card"
    # And a platform that does not thread never sees a "last post".
    shaped = posting_service.shape_for_platform(_thread_content(thread_link_last=True), FacebookAdapter({}), {})
    assert shaped.link_placement == "comment"


async def test_auto_thread_splits_only_where_it_is_too_long(handoff, session, registered):
    response = await handoff.post(body(text=LONG, auto_thread=True, thread_link="last", validate_only=True))
    verdicts = response.json()["platforms"]
    assert all(v["ok"] for v in verdicts.values()), verdicts
    assert len(verdicts["bluesky"]["thread"]) > 1
    assert verdicts["bluesky"]["link_placement"] == "thread_last"
    assert "thread" not in verdicts["facebook"]

    response = await handoff.post(body(text=LONG, auto_thread=True, thread_link="last"))
    await session.rollback()
    post = await session.get(ScheduledPost, response.json()["id"])
    assert post.options["auto_thread"] is True and post.options["thread_link"] == "last"
    outcome = await posting_service.execute_post(session, post)
    assert outcome.status == "posted", outcome.message


async def _media(handoff, color):
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), color).save(buffer, "PNG")
    return (await _upload(handoff, buffer.getvalue())).json()["media_id"]


async def test_a_thread_carries_each_posts_photo_hashtags_and_topic(handoff, session, registered, media_root):
    first, second = await _media(handoff, (200, 0, 0)), await _media(handoff, (0, 200, 0))
    response = await handoff.post(body(
            thread=["One.", "", "Two.", "Three."],
            images=[first, second],
            thread_meta=[
                {"images": [0], "hashtags": ["Economy"]},
                {"topic": "dropped with its blank post"},
                {"images": [1], "topic": "Markets"},
            ],
        ))
    assert response.status_code == 201, response.json()
    await session.rollback()
    post = await session.get(ScheduledPost, response.json()["id"])
    assert post.options["thread"]["parts"] == ["One.", "Two.", "Three."]
    assert post.options["thread"]["meta"] == [
        {"images": [0], "hashtags": ["Economy"]},
        {"images": [1], "topic": "Markets"},
        {},
    ]
    listed = await handoff.statuses(post.id)
    assert listed.json()["posts"][0]["content"]["thread_meta"][1] == {"images": [1], "topic": "Markets"}


@pytest.mark.parametrize(
    ("meta", "words"),
    [
        ([{"images": [5]}], "names photo 6"),
        ([{"topic": "A & B"}], "topic"),
        ([{"topic": "x" * 60}], "topic"),
    ],
)
async def test_bad_thread_meta_is_refused_not_healed(handoff, registered, media_root, meta, words):
    media = await _media(handoff, (1, 2, 3))
    response = await handoff.post(body(thread=["One.", "Two."], images=[media], thread_meta=meta))
    assert response.status_code == 422 and words in response.json()["error"]


async def test_two_posts_naming_one_photo_each_get_their_own_file(
    handoff, session, registered, media_root
):
    """Regression: both posts pointed at one file, and the first to go out (or
    be cancelled) deleted the second's photo with its own."""
    media_id = (await _upload(handoff)).json()["media_id"]
    first = await handoff.post(body(images=[media_id]))
    second = await handoff.post(body(images=[media_id]))
    assert first.status_code == second.status_code == 201, second.text

    await session.rollback()
    a = (await session.get(ScheduledPost, first.json()["id"])).options["image_paths"]
    b = (await session.get(ScheduledPost, second.json()["id"])).options["image_paths"]
    assert a == [str(settings.uploads_dir / media_id)], "the first use keeps the upload"
    assert b != a and all(Path(p).is_file() for p in a + b)


# --- A/B tests handed over by the curator ---


async def test_two_versions_with_one_ref_make_one_test(handoff, session, registered):
    from hub.posting.models import PostTest
    from hub.posting.services import ab_tests

    ab = {"ref": "pair-0123456789", "change": "wording", "name": "Fed: question or statement",
          "expectation": "The question wins"}
    first = await handoff.post(body(
        platforms={"bluesky": {}}, ab={**ab, "label": "A", "description": "as written"}))
    second = await handoff.post(body(
        platforms={"bluesky": {}}, text="Did the Fed hold rates again? According to Reuters, yes.",
        ab={**ab, "label": "B", "description": "new wording: as a question"}))
    assert first.status_code == 201 and second.status_code == 201, second.text
    # A retried hand-off changes nothing.
    again = await handoff.post(body(
        idempotency_key="x" * 20, platforms={"bluesky": {}}, ab={**ab, "label": "B"}))
    assert again.status_code == 201

    await session.rollback()
    (test,) = (await session.execute(select(PostTest))).scalars().all()
    assert test.source == "curator" and test.change_kind == "wording" and test.expectation == "The question wins"
    loaded = await ab_tests.load_test(session, test.id)
    assert {v.label: v.description for v in loaded.variants} == {"A": "as written", "B": "new wording: as a question"}
    assert {v.label: len(v.members) for v in loaded.variants} == {"A": 1, "B": 2}


async def test_an_ab_version_goes_to_one_platform(handoff, session, registered):
    answer = await handoff.post(body(
        ab={"ref": "pair-0123456789", "label": "A", "change": "photo"}))
    assert answer.status_code == 422 and "one platform" in answer.json()["error"]


async def test_a_third_running_test_is_refused_but_its_twin_joins(handoff, session, registered):
    for n in range(2):
        made = await handoff.post(body(
            platforms={"bluesky": {}}, ab={"ref": f"pair-{n:012d}", "label": "A", "change": "photo"}))
        assert made.status_code == 201
    third = await handoff.post(body(
        platforms={"bluesky": {}}, ab={"ref": "pair-999999999999", "label": "A", "change": "photo"}))
    assert third.status_code == 422 and "already has 2 tests running" in third.json()["error"]
    twin = await handoff.post(body(
        platforms={"bluesky": {}}, ab={"ref": "pair-000000000000", "label": "B", "change": "photo"}))
    assert twin.status_code == 201, "the second version of a test already running is never refused"


# --- the curator's own client, against the real hand-off ---


async def test_the_curator_client_reaches_the_hand_off_in_process(session, registered, media_root):
    """``hub.curator.handoff.PostingClient`` as the curator uses it, with no fake between it
    and these functions: a photo, a post, its status, a refusal, a move and a cancel."""
    from datetime import timedelta

    from hub.curator.handoff import PostingClient, PostingRejected

    client = PostingClient()
    folder = settings.media_root / "curator-side"
    folder.mkdir()
    photo = folder / "a.png"
    photo.write_bytes(_png_bytes())
    media_id = await client.upload_media(photo, "image/png")
    assert photo.is_file(), "the curator keeps its own copy"

    later = utcnow() + timedelta(hours=3)
    sent = await client.submit(body(images=[media_id], scheduled_time=_iso(later)))
    assert sent.droplet_post_id and sent.platforms["mastodon"]["ok"] is True
    (status,) = await client.statuses([sent.droplet_post_id])
    assert status["status"] == "pending" and status["content"]["edited_at"] is None

    moved = await client.reschedule(sent.droplet_post_id, _iso(later + timedelta(hours=1)))
    assert moved == (later + timedelta(hours=1)).replace(microsecond=0).isoformat()
    assert await client.cancel(sent.droplet_post_id) == "cancelled"
    with pytest.raises(PostingRejected, match="only a pending post"):
        await client.cancel(sent.droplet_post_id)
    with pytest.raises(PostingRejected) as refused:
        await client.submit(body(text="x" * 400, hashtags=[], platforms={"bluesky": {}}))
    assert refused.value.reasons() and "bluesky" in refused.value.reasons()[0]
    with pytest.raises(PostingRejected) as gone:
        await client.submit(body(images=["missing.png"]))
    assert gone.value.unknown_images == ["missing.png"]
