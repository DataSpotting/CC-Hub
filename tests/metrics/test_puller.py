"""Pulling from a fake of the posting app's /api/export/*, into a real database."""
from datetime import datetime

import httpx
import pytest
from sqlalchemy import text

from cypher_metrics.db import make_engine
from cypher_metrics.posting_client import PostingClient, PostingError
from cypher_metrics.puller import Puller

NOW = datetime(2026, 10, 28, 12, 0)


class FakePosting:
    """Serves the lists the real routes would, paged by after_id, filtered by since."""

    def __init__(self):
        self.posts, self.engagement, self.followers, self.comments, self.tests = [], [], [], [], []
        self.calls = []

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        if request.headers.get("authorization") != "Bearer test-token":
            return httpx.Response(401, json={"detail": "Wrong or missing metrics token."})
        name = request.url.path.rsplit("/", 1)[1]
        if name == "ping":
            return httpx.Response(200, json={"ok": True})
        q = request.url.params
        self.calls.append((name, dict(q)))
        rows = [r for r in getattr(self, name) if r["id"] > int(q.get("after_id", 0))]
        if "since" in q:
            key, cut = {"posts": ("posted_at", q["since"]), "comments": ("fetched_at", q["since"])}.get(name, ("day", q["since"][:10]))
            rows = [r for r in rows if r[key][:len(cut)] >= cut[:len(r[key])] or r[key] >= cut]
        limit = int(q.get("limit", 500))
        page, more = rows[:limit], len(rows) > limit
        return httpx.Response(200, json={"items": page, "next_after_id": page[-1]["id"] if page else int(q.get("after_id", 0)), "more": more})


def post(id, platform="bluesky", external_id=None, **over):
    return {"id": id, "platform": platform, "external_id": external_id or f"ext{id}", "permalink": f"https://x/{id}",
            "origin": "system", "status": "live", "posted_at": "2026-10-20T10:00:00+00:00", "kind": "thread",
            "text": f"text {id}", **over}


def reading(id, post_id, platform="bluesky", **over):
    base = {"id": id, "published_post_id": post_id, "platform": platform, "checkpoint": 7,
            "fetched_at": "2026-10-27T10:00:00+00:00", "likes": 5, "reposts": 1, "replies": 2, "quotes": 0, "views": None, "saves": None,
            "thread_posts": 2, "thread_read": 2, "own_replies": 1, "head": None}
    return {**base, **over}


@pytest.fixture
def fake():
    return FakePosting()


async def run(settings, fake):
    engine = make_engine(settings)
    try:
        async with PostingClient(settings, transport=fake.transport()) as client:
            return await Puller(engine, client, settings, now=NOW).run()
    finally:
        await engine.dispose()


async def rows(settings, sql, **params):
    engine = make_engine(settings)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), params)).all()
    finally:
        await engine.dispose()


async def test_pulls_posts_readings_and_followers(migrated, fake):
    fake.posts = [post(1), post(2, "mastodon", kind="quote", text=None)]
    fake.engagement = [reading(1, 1), reading(2, 2, "mastodon", likes=0, thread_posts=None, thread_read=None, own_replies=None)]
    fake.followers = [{"id": 1, "platform": "bluesky", "day": "2026-10-27", "taken_at": "2026-10-27T03:00:00+00:00", "followers": 40}]

    report = await run(migrated, fake)

    # Posts and follower days are each read twice: by cursor, then by recent window.
    assert report.ok and (report.posts, report.readings, report.follower_days) == (4, 2, 2)
    items = await rows(migrated, "SELECT external_id, kind, post_ref, availability, published_at FROM content_item ORDER BY id")
    assert [(i[0], i[1], i[2], i[3]) for i in items] == [("ext1", "thread", "1", "public"), ("ext2", "post", "2", "public")]
    assert items[0][4] == datetime(2026, 10, 20, 10, 0)
    snaps = await rows(migrated, "SELECT basis, checkpoint, source_ref, likes, comments, reposts, views, thread_posts, own_replies, taken_at "
                                 "FROM item_snapshot ORDER BY id")
    assert snaps[0] == ("cumulative", 7, "posting:engagement:1", 5, 2, 1, None, 2, 1, datetime(2026, 10, 27, 10, 0))
    assert snaps[1][3] == 0 and snaps[1][6] is None  # zero is kept, and so is "not reported"
    assert (await rows(migrated, "SELECT COUNT(*) FROM content_text"))[0][0] == 1  # no text, no row
    assert (await rows(migrated, "SELECT followers, reading_date FROM account_snapshot"))[0][0] == 40
    assert {r[0] for r in await rows(migrated, "SELECT status FROM reading_run")} == {"ok"}


async def test_a_second_run_changes_nothing_and_new_data_is_added(migrated, fake):
    fake.posts = [post(1)]
    fake.engagement = [reading(1, 1)]
    await run(migrated, fake)
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT COUNT(*) FROM item_snapshot"))[0][0] == 1
    assert (await rows(migrated, "SELECT COUNT(*) FROM content_item"))[0][0] == 1

    fake.engagement.append(reading(2, 1, checkpoint=15, likes=9))
    fake.calls.clear()
    await run(migrated, fake)
    assert [r[0] for r in await rows(migrated, "SELECT likes FROM item_snapshot ORDER BY id")] == [5, 9]
    # It asked only for readings after the last one it had.
    assert ("engagement", {"after_id": "1", "limit": "500"}) in fake.calls


async def test_a_removed_post_is_picked_up_by_the_recent_window_and_a_changed_text_is_a_new_version(migrated, fake):
    fake.posts = [post(1)]
    await run(migrated, fake)
    fake.posts = [post(1, status="removed", text="edited text")]
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT availability FROM content_item"))[0][0] == "removed"
    assert (await rows(migrated, "SELECT COUNT(*) FROM content_text"))[0][0] == 2


async def test_a_follower_day_read_again_is_replaced_not_added(migrated, fake):
    day = {"id": 1, "platform": "bluesky", "day": "2026-10-27", "taken_at": "2026-10-27T03:00:00+00:00", "followers": 40}
    fake.followers = [day]
    await run(migrated, fake)
    fake.followers = [{**day, "followers": 42, "taken_at": "2026-10-27T20:00:00+00:00"}]
    await run(migrated, fake)
    assert await rows(migrated, "SELECT followers FROM account_snapshot") == [(42,)]


async def test_pages_are_followed_and_the_cursor_is_kept(migrated, fake):
    fake.posts = [post(i) for i in range(1, 6)]
    fake.engagement = [reading(i, i) for i in range(1, 6)]
    migrated.posting_page_size = 2
    report = await run(migrated, fake)
    assert report.readings == 5
    cursors = dict(await rows(migrated, "SELECT stream, after_id FROM pull_cursor"))
    assert cursors["engagement"] == 5 and cursors["posts"] == 5


async def test_a_reading_for_an_unknown_post_stops_that_stream_and_keeps_what_came_before(migrated, fake):
    fake.posts = [post(1)]
    fake.engagement = [reading(1, 1), reading(2, 99), reading(3, 1)]
    report = await run(migrated, fake)
    assert not report.ok and "post 99" in report.stopped["engagement"]
    assert (await rows(migrated, "SELECT COUNT(*) FROM item_snapshot"))[0][0] == 1
    assert dict(await rows(migrated, "SELECT stream, after_id FROM pull_cursor"))["engagement"] == 1
    assert "post 99" in (await rows(migrated, "SELECT error FROM reading_run WHERE error IS NOT NULL"))[0][0]

    fake.posts.append(post(99, "mastodon"))
    fake.engagement[1] = reading(2, 99, "mastodon")
    report = await run(migrated, fake)
    assert report.ok and (await rows(migrated, "SELECT COUNT(*) FROM item_snapshot"))[0][0] == 3


async def test_a_wrong_token_is_reported_not_swallowed(migrated, fake):
    migrated.posting_api_token = "wrong"
    engine = make_engine(migrated)
    try:
        async with PostingClient(migrated, transport=fake.transport()) as client:
            with pytest.raises(PostingError, match="401"):
                await client.ping()
            report = await Puller(engine, client, migrated, now=NOW).run()
    finally:
        await engine.dispose()
    assert "posts" in report.stopped and "engagement" not in report.stopped
    assert (await rows(migrated, "SELECT COUNT(*) FROM content_item"))[0][0] == 0


async def test_no_token_means_no_pull(migrated):
    migrated.posting_api_token = ""
    with pytest.raises(PostingError, match="POSTING_API_TOKEN"):
        PostingClient(migrated)


async def test_a_post_without_a_platform_id_is_kept_under_its_own_id(migrated, fake):
    fake.posts = [post(7, external_id="x")]
    fake.posts[0]["external_id"] = None
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT external_id FROM content_item"))[0][0] == "posting-id:7"


async def test_a_complete_pull_is_marked_and_a_partial_one_is_not(migrated, fake):
    from cypher_metrics.run import last_ok_pull

    fake.posts = [post(1)]
    fake.engagement = [reading(1, 99)]
    engine = make_engine(migrated)
    try:
        await run(migrated, fake)
        assert await last_ok_pull(engine) is None
        fake.engagement = [reading(1, 1)]
        await run(migrated, fake)
        assert await last_ok_pull(engine) is not None
    finally:
        await engine.dispose()


async def test_the_analysis_details_and_reach_are_kept_and_filled_in_on_a_reread(migrated, fake):
    fake.posts = [post(1, "facebook", kind="text_photo", kind_label="Text + photo", content_type="custom_text",
                       topic=None, author_field="Labor", image_count=1, scheduled_post_id=77)]
    fake.engagement = [reading(1, 1, "facebook")]  # an older posting app: no reach yet
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT content_type, kind_key, kind_label, author_field, image_count, scheduled_post_id "
                                 "FROM posting_item")) == [("custom_text", "text_photo", "Text + photo", "Labor", 1, 77)]
    assert (await rows(migrated, "SELECT reach FROM item_snapshot")) == [(None,)]

    fake.engagement = [reading(1, 1, "facebook", reach=340)]  # the posting app now sends reach
    from cypher_metrics.pull import reread_posting

    engine = make_engine(migrated)
    try:
        await reread_posting(engine)
    finally:
        await engine.dispose()
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT reach, likes FROM item_snapshot")) == [(340, 5)]  # filled in, nothing doubled
    assert (await rows(migrated, "SELECT COUNT(*) FROM posting_item")) == [(1,)]


async def test_author_card_links_and_a_threads_opening_post_are_kept_and_filled_in_on_a_reread(migrated, fake):
    fake.posts = [post(1, "bluesky", kind="quote_image", content_type="quote_image")]  # an older posting app
    fake.engagement = [reading(1, 1)]
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT author_name, card_layout, link_count, link_placement FROM posting_item")) == [
        (None, None, None, None)]
    assert (await rows(migrated, "SELECT head_likes FROM item_snapshot")) == [(None,)]

    fake.posts = [post(1, "bluesky", kind="quote_image", content_type="quote_image", author_name="Maya Angelou",
                       card_preset="portrait", card_theme="#123456|#abcdef", card_layout="overlay",
                       link_count=1, link_placement="card")]
    fake.engagement = [reading(1, 1, head={"likes": 3, "reposts": 1, "replies": 0, "quotes": 0, "views": None, "saves": None})]
    from cypher_metrics.pull import reread_posting

    engine = make_engine(migrated)
    try:
        await reread_posting(engine)
    finally:
        await engine.dispose()
    await run(migrated, fake)
    assert (await rows(migrated, "SELECT author_name, card_preset, card_theme, card_layout, link_count, link_placement "
                                 "FROM posting_item")) == [("Maya Angelou", "portrait", "#123456|#abcdef", "overlay", 1, "card")]
    assert (await rows(migrated, "SELECT head_likes, head_reposts, head_comments, head_quotes, head_saves, likes FROM item_snapshot")) == [
        (3, 1, 0, 0, None, 5)]


async def test_youtube_videos_a_post_linked_to_are_kept_and_replaced_on_a_reread(migrated, fake):
    from cypher_metrics.puller import youtube_ids

    assert youtube_ids(["https://youtu.be/dQw4w9WgXcQ?t=3", "x https://www.youtube.com/watch?feature=a&v=abcdefghijk y",
                        "https://m.youtube.com/shorts/ABCDEFGHIJK", "youtube.com/watch?v=short", "https://youtu.be/dQw4w9WgXcQ",
                        "https://www.youtube.com/watch?v=abcdefghijkl"]) == ["dQw4w9WgXcQ", "abcdefghijk", "ABCDEFGHIJK"]
    fake.posts = [post(1, link_urls=["https://youtu.be/dQw4w9WgXcQ"], text="watch https://www.youtube.com/shorts/ABCDEFGHIJK")]
    await run(migrated, fake)
    assert sorted(await rows(migrated, "SELECT video_id FROM posting_video_link")) == [("ABCDEFGHIJK",), ("dQw4w9WgXcQ",)]

    fake.posts = [post(1, link_urls=["https://news.example/a"], text="no video now")]
    from cypher_metrics.pull import reread_posting

    engine = make_engine(migrated)
    try:
        await reread_posting(engine)
    finally:
        await engine.dispose()
    await run(migrated, fake)
    assert await rows(migrated, "SELECT video_id FROM posting_video_link") == []
