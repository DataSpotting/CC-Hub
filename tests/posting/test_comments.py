"""Comments under the account's posts: each platform's reader against a fake of its API, reading
them with the numbers, and the export the metrics app pulls."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from hub.posting.models import PostComment, PublishedPost
from hub.posting.services import engagement_service as eng
from hub.posting.services.platforms import bluesky, facebook, instagram, mastodon, threads
from hub.posting.services.platforms.base import (
    MAX_COMMENTS,
    Metrics,
    PlatformError,
    PostGone,
    RemoteComment,
)
from hub.posting.timeutils import utcnow
from tests.posting.test_engagement import FakeAdapter, _mock, _published
from tests.posting.test_export import AUTH, client  # noqa: F401 (the fixture)

DAY = timedelta(days=1)


# --- Each platform -----------------------------------------------------------------------


async def test_bluesky_flattens_the_thread_and_knows_its_own_replies(monkeypatch):
    def reply(uri, handle, text, *, replies=(), likes=0):
        return {"post": {"uri": uri, "author": {"handle": handle, "displayName": handle.split(".")[0].title()},
                         "record": {"text": text, "createdAt": "2026-11-01T10:00:00.000Z"}, "likeCount": likes},
                "replies": list(replies)}

    def handler(request):
        params = request.url.params
        assert request.url.path.endswith("getPostThread") and params["uri"] == "at://me/post/1"
        if params["uri"] == "at://gone":
            return httpx.Response(400, json={"error": "NotFound"})
        return httpx.Response(200, json={"thread": {"post": {"uri": "at://me/post/1"}, "replies": [
            reply("at://a/1", "ann.bsky.social", "Where is the vote?", likes=3,
                  replies=[reply("at://me/2", "me.bsky.social", "Thursday at noon.")]),
            {"$type": "app.bsky.feed.defs#blockedPost", "uri": None},
            reply("at://b/1", "bo.bsky.social", "Great piece"),
        ]}})

    _mock(monkeypatch, bluesky, "build_appview_client", handler)
    found = await bluesky.BlueskyAdapter({"handle": "@Me.bsky.social", "app_password": "x"}).list_comments("at://me/post/1")
    assert [(c.external_id, c.parent_external_id, c.own) for c in found] == [
        ("at://a/1", None, False), ("at://me/2", "at://a/1", True), ("at://b/1", None, False)]
    assert (found[0].author_handle, found[0].author_name, found[0].likes, found[0].text) == (
        "ann.bsky.social", "Ann", 3, "Where is the vote?")
    assert found[0].posted_at == datetime(2026, 11, 1, 10, 0)


async def test_mastodon_reads_the_context_and_its_own_account(monkeypatch):
    def handler(request):
        if request.url.path.endswith("verify_credentials"):
            return httpx.Response(200, json={"id": "42"})
        if request.url.path.endswith("/99/context"):
            return httpx.Response(404, json={"error": "Record not found"})
        return httpx.Response(200, json={"ancestors": [], "descendants": [
            {"id": "7", "in_reply_to_id": "5", "content": "<p>Is this <b>true</b>?</p>", "created_at": "2026-11-01T09:00:00Z",
             "favourites_count": 2, "account": {"id": "8", "acct": "kim@example.social", "display_name": "Kim"}},
            {"id": "9", "in_reply_to_id": "7", "content": "<p>Yes.</p>", "created_at": "2026-11-01T09:30:00Z",
             "favourites_count": 0, "account": {"id": "42", "acct": "me", "display_name": ""}},
        ]})

    adapter = mastodon.MastodonAdapter({"instance_url": "https://masto.test", "access_token": "t"})
    monkeypatch.setattr(adapter, "_client", lambda: httpx.AsyncClient(base_url="https://masto.test",
                                                                       transport=httpx.MockTransport(handler)))
    found = await adapter.list_comments("5")
    assert [(c.external_id, c.parent_external_id, c.own, c.text) for c in found] == [
        ("7", None, False, "Is this true?"), ("9", "7", True, "Yes.")]
    assert found[0].author_handle == "kim@example.social" and found[1].author_name is None
    with pytest.raises(PostGone):
        await adapter.list_comments("99")


async def test_facebook_pages_through_comments_and_names_its_own_page(monkeypatch):
    pages = {
        None: {"data": [{"id": "c1", "message": "First!", "created_time": "2026-11-01T09:00:00+0000",
                         "from": {"id": "u1", "name": "Pat"}, "like_count": 4}],
               "paging": {"cursors": {"after": "A"}, "next": "https://graph/next"}},
        "A": {"data": [{"id": "c2", "message": "Thanks Pat", "created_time": "2026-11-01T10:00:00+0000",
                        "from": {"id": "PAGE", "name": "Cypher Report"}, "parent": {"id": "c1"}}],
              "paging": {"cursors": {"after": "B"}}},
    }

    def handler(request):
        params = request.url.params
        assert request.url.path.endswith("/PAGE_1/comments") and params["filter"] == "stream"
        return httpx.Response(200, json=pages[params.get("after")])

    _mock(monkeypatch, facebook, "build_client", handler)
    adapter = facebook.FacebookAdapter({"page_id": "PAGE", "page_access_token": "t"})
    found = await adapter.list_comments("PAGE_1")
    assert [(c.external_id, c.parent_external_id, c.own, c.author_name, c.likes) for c in found] == [
        ("c1", None, False, "Pat", 4), ("c2", "c1", True, "Cypher Report", None)]


async def test_facebook_without_the_permission_says_so(monkeypatch):
    def handler(request):
        return httpx.Response(400, json={"error": {"code": 200, "message": "(#200) Requires pages_read_user_content"}})

    _mock(monkeypatch, facebook, "build_client", handler)
    with pytest.raises(PlatformError, match="pages_read_user_content"):
        await facebook.FacebookAdapter({"page_id": "PAGE", "page_access_token": "t"}).list_comments("PAGE_1")


async def test_instagram_reads_comments_with_their_replies(monkeypatch):
    def handler(request):
        assert "replies{" in request.url.params["fields"]
        return httpx.Response(200, json={"data": [
            {"id": "1", "text": "Love it", "timestamp": "2026-11-01T09:00:00+0000", "username": "fan", "like_count": 2,
             "from": {"id": "9", "username": "fan"},
             "replies": {"data": [{"id": "2", "text": "Thank you!", "timestamp": "2026-11-01T09:10:00+0000",
                                   "username": "cypherreport", "from": {"id": "IGUSER"}}]}}]})

    _mock(monkeypatch, instagram, "build_client", handler)
    adapter = instagram.InstagramAdapter({"ig_user_id": "IGUSER", "access_token": "t"})
    monkeypatch.setattr(adapter, "_client", lambda: instagram.build_client())
    found = await adapter.list_comments("M1")
    assert [(c.external_id, c.parent_external_id, c.own, c.author_handle) for c in found] == [
        ("1", None, False, "fan"), ("2", "1", True, "cypherreport")]


async def test_threads_reads_the_whole_conversation(monkeypatch):
    def handler(request):
        assert request.url.path.endswith("/T1/conversation")
        return httpx.Response(200, json={"data": [
            {"id": "r1", "text": "Source?", "timestamp": "2026-11-01T09:00:00+0000", "username": "lee",
             "replied_to": {"id": "T1"}, "is_reply_owned_by_me": False},
            {"id": "r2", "text": "AP, linked above", "timestamp": "2026-11-01T09:05:00+0000", "username": "me",
             "replied_to": {"id": "r1"}, "is_reply_owned_by_me": True},
        ]})

    _mock(monkeypatch, threads, "build_client", handler)
    found = await threads.ThreadsAdapter({"access_token": "t", "user_id": "U"}).list_comments("T1")
    assert [(c.external_id, c.parent_external_id, c.own) for c in found] == [("r1", None, False), ("r2", "r1", True)]


async def test_a_viral_post_costs_at_most_the_cap(monkeypatch):
    def handler(request):
        after = int(request.url.params.get("after") or 0)
        rows = [{"id": f"c{after + i}", "message": "x", "from": {"id": "u"}} for i in range(100)]
        return httpx.Response(200, json={"data": rows, "paging": {"cursors": {"after": str(after + 100)}, "next": "more"}})

    _mock(monkeypatch, facebook, "build_client", handler)
    found = await facebook.FacebookAdapter({"page_id": "PAGE", "page_access_token": "t"}).list_comments("PAGE_1")
    assert len(found) == MAX_COMMENTS


# --- Read with the numbers ----------------------------------------------------------------


class CommentingFake(FakeAdapter):
    supports_comments = True

    def __init__(self):
        super().__init__()
        self.comments: dict[str, list[RemoteComment]] = {}
        self.comment_refusal: str | None = None
        self.comments_asked: list[str] = []

    async def list_comments(self, external_id):
        self.comments_asked.append(external_id)
        if self.comment_refusal:
            raise PlatformError(self.comment_refusal)
        return self.comments.get(external_id, [])


@pytest.fixture
def fake(monkeypatch):
    adapter = CommentingFake()

    async def get(self, platform):
        return adapter if platform == "bluesky" else None

    monkeypatch.setattr(eng._Adapters, "get", get)
    return adapter


async def _comments(session):
    await session.rollback()
    return list((await session.execute(select(PostComment).order_by(PostComment.external_id))).scalars())


async def test_comments_are_read_with_the_numbers_and_updated_not_doubled(session, fake):
    now = utcnow()
    row = await _published(session, "at://p", now - 2 * DAY,
                           extra={"thread": {"ids": ["at://p", "at://p2"]}, "response": {"thread": {"posts": ["a", "b"]}}})
    row_id = row.id
    fake.comments["at://p"] = [RemoteComment("at://c1", "Where?", now - DAY, "ann.bsky.social", likes=1),
                               RemoteComment("at://p2", "b", now - DAY, "me.bsky.social", parent_external_id=None, own=True)]
    report, _ = await eng.daily(now=now)
    assert report.comments_by == {"bluesky": 2} and "2 comments read" in report.summary()
    assert fake.comments_asked == ["at://p"]  # the thread's first post: its replies come at every depth
    stored = await _comments(session)
    assert [(c.external_id, c.own, c.likes, c.published_post_id) for c in stored] == [
        ("at://c1", False, 1, row_id), ("at://p2", True, None, row_id)]

    fake.comments["at://p"][0] = RemoteComment("at://c1", "Where? (edited)", now - DAY, "ann.bsky.social", likes=5)
    later = now + 6 * DAY
    await eng.daily(now=later)  # the day-7 reading
    stored = await _comments(session)
    assert len(stored) == 2 and (stored[0].text, stored[0].likes) == ("Where? (edited)", 5)
    assert abs(stored[0].fetched_at - later) <= timedelta(seconds=1)  # the column keeps whole seconds


async def test_a_comment_failure_keeps_the_reading_and_is_noted(session, fake):
    now = utcnow()
    row = await _published(session, "at://p", now - 2 * DAY)
    row_id = row.id
    fake.numbers["at://p"] = Metrics(likes=3)
    fake.comment_refusal = "Requires threads_read_replies"
    report, _ = await eng.daily(now=now)
    assert report.taken == 1 and report.comment_errors == {"bluesky": "Requires threads_read_replies"}
    await session.rollback()
    session.expire_all()  # the row was loaded here before the pass changed it
    row = await session.get(PublishedPost, row_id)
    assert row.extra["comments_error"] == "Requires threads_read_replies"
    status = await eng.platform_status(session)
    assert status["bluesky"]["comments_error"] == "Requires threads_read_replies"
    assert "error" not in status["bluesky"]  # the numbers were fine

    fake.comment_refusal = None
    await eng.read_comments(session, row_id, "bluesky", "at://p", fake, eng.RunReport(), now=now)
    await session.rollback()
    session.expire_all()
    assert "comments_error" not in ((await session.get(PublishedPost, row_id)).extra or {})


async def test_a_platform_without_comments_is_not_asked(session, fake):
    plain = FakeAdapter()  # no supports_comments
    assert await eng.read_comments(session, 1, "reddit", "x", plain, eng.RunReport(), now=utcnow()) == 0


# --- The export ---------------------------------------------------------------------------


async def test_the_export_pages_comments_and_re_reads_by_when_they_were_read(client, session):  # noqa: F811
    t = datetime(2026, 11, 1, 12, 0)
    post = PublishedPost(platform="bluesky", external_id="at://p", posted_at=t - DAY, text_sent="x")
    session.add(post)
    await session.flush()
    session.add_all([
        PostComment(published_post_id=post.id, platform="bluesky", external_id="at://c1", text="Where?",
                    author_handle="ann", posted_at=t, likes=2, own=False, fetched_at=t),
        PostComment(published_post_id=post.id, platform="bluesky", external_id="at://c2", text="Here.",
                    author_handle="me", parent_external_id="at://c1", posted_at=t, own=True, fetched_at=t + 6 * DAY),
    ])
    await session.commit()
    first = (await client.get("/api/export/comments?limit=1", headers=AUTH)).json()
    assert first["more"] is True and first["items"][0]["external_id"] == "at://c1"
    assert first["items"][0]["posted_at"] == "2026-11-01T12:00:00+00:00" and first["items"][0]["own"] is False
    rest = (await client.get(f"/api/export/comments?after_id={first['next_after_id']}", headers=AUTH)).json()
    assert [(i["external_id"], i["parent_external_id"], i["own"]) for i in rest["items"]] == [("at://c2", "at://c1", True)]
    recent = (await client.get("/api/export/comments?since=2026-11-05T00:00:00%2B00:00", headers=AUTH)).json()
    assert [i["external_id"] for i in recent["items"]] == ["at://c2"]
    assert (await client.get("/api/export/comments")).status_code == 401
