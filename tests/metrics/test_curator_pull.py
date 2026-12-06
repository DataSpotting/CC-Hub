"""The curator's context for each post: pulled from a fake of its /api/export/posts, joined to the
posting app's posts by the scheduled post id, and turned into What works groups on the Posts page."""
from datetime import datetime

import httpx
import pytest

from hub.metrics.config import Settings
from hub.metrics.curator_client import CuratorClient, CuratorError
from hub.metrics.curator_puller import CuratorPuller
from hub.metrics.db import make_engine
from hub.metrics.insights import text
from tests.metrics.test_puller import FakePosting, post, rows
from tests.metrics.test_puller import run as run_posting

NOW = datetime(2026, 11, 9, 12, 0)


class FakeCurator:
    def __init__(self):
        self.posts: list[dict] = []
        self.status = 200

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        if request.headers.get("authorization") != "Bearer curator-token":
            return httpx.Response(401, json={"detail": "Wrong or missing token."})
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "The export is off: METRICS_API_TOKEN is not set."})
        if request.url.path.endswith("/ping"):
            return httpx.Response(200, json={"ok": True})
        q = request.url.params
        after, limit = int(q.get("after_id", 0)), int(q.get("limit", 200))
        page = [p for p in self.posts if p["id"] > after][:limit]
        more = len([p for p in self.posts if p["id"] > after]) > limit
        return httpx.Response(200, json={"items": page, "next_after_id": page[-1]["id"] if page else after, "more": more})


def item(id, droplet_post_id, **over):
    base = {"id": id, "droplet_post_id": droplet_post_id, "kind": "article", "status": "sent", "model_version": "llama",
            "edited": True, "story_topic": "Labor", "hours_to_post": 2.5, "outlet": "AP", "outlet_provider": "mbfc",
            "outlet_reliability": 0.85, "outlet_band": "high", "outlet_lean": "Least Biased", "outlet_lean_score": 0.0,
            "score": 71.23, "relevance": 4, "trend_boost": 0.5, "shelf_life": "news",
            "rating": {"interest": 5, "factuality": 5, "reasons": ["important", "local"], "rated_at": "2026-11-01T10:00:00+00:00"}}
    return {**base, **over}


def settings(db: Settings) -> Settings:
    return Settings(_env_file=None, **{**db.model_dump(), "curator_api_token": "curator-token", "curator_url": "http://curator.test"})


async def pull(db, fake):
    s = settings(db)
    engine = make_engine(s)
    try:
        async with CuratorClient(s, transport=fake.transport()) as client:
            return await CuratorPuller(engine, client, now=NOW).run()
    finally:
        await engine.dispose()


async def test_each_post_is_stored_with_its_rating_and_reasons_and_a_re_read_replaces_them(migrated):
    fake = FakeCurator()
    fake.posts = [item(1, 500), item(2, 501, rating=None, kind="summary", edited=False), item(3, None)]
    report = await pull(migrated, fake)
    assert report.ok and report.posts == 2  # one not handed to the posting app yet
    got = await rows(migrated, "SELECT scheduled_post_id, kind, outlet, outlet_band, rating_interest, edited, hours_to_post "
                               "FROM curator_post ORDER BY scheduled_post_id")
    assert [tuple(r[:6]) + (float(r[6]),) for r in got] == [(500, "article", "AP", "high", 5, 1, 2.5),
                                                            (501, "summary", "AP", "high", None, 0, 2.5)]
    assert await rows(migrated, "SELECT reason FROM curator_rating_reason ORDER BY reason") == [("important",), ("local",)]
    fake.posts[1] = item(2, 501, rating={"interest": 2, "factuality": 4, "reasons": ["not new"], "rated_at": None})
    await pull(migrated, fake)
    assert await rows(migrated, "SELECT rating_interest FROM curator_post WHERE scheduled_post_id = 501") == [(2,)]
    assert await rows(migrated, "SELECT reason FROM curator_rating_reason WHERE scheduled_post_id = 501") == [("not new",)]
    assert await rows(migrated, "SELECT COUNT(*) FROM pull_cursor c JOIN source s ON s.id = c.source_id "
                                "WHERE s.name = 'curator' AND c.stream = 'complete'") == [(1,)]


async def test_odd_values_are_dropped_not_stored(migrated):
    fake = FakeCurator()
    fake.posts = [item(1, 500, relevance=9, outlet_reliability="high", edited="yes", rating={"interest": True, "reasons": [3, " a "]})]
    await pull(migrated, fake)
    got = await rows(migrated, "SELECT relevance, outlet_reliability, edited, rating_interest FROM curator_post")
    assert got == [(None, None, None, None)]
    assert await rows(migrated, "SELECT reason FROM curator_rating_reason") == [("a",)]


async def test_a_curator_that_cannot_be_read_stops_with_its_reason(migrated):
    fake = FakeCurator()
    fake.status = 503
    report = await pull(migrated, fake)
    assert not report.ok and "METRICS_API_TOKEN is not set" in report.stopped["posts"]
    with pytest.raises(CuratorError, match="CURATOR_API_TOKEN is not set"):
        CuratorClient(migrated)


async def test_the_posting_app_s_outlet_is_kept_and_the_story_joins_the_post(migrated):
    posting = FakePosting()
    posting.posts = [post(1, "bluesky", kind="news_link", scheduled_post_id=500, news_source="AP"), post(2, "mastodon")]
    await run_posting(migrated, posting)
    assert await rows(migrated, "SELECT news_source FROM posting_item ORDER BY content_item_id") == [("AP",), (None,)]
    fake = FakeCurator()
    fake.posts = [item(1, 500)]
    await pull(migrated, fake)
    from hub.metrics.insights import posts as ps

    engine = make_engine(migrated)
    try:
        async with engine.connect() as conn:
            loaded = await ps.load_posts(conn, datetime(2026, 1, 1), datetime(2027, 1, 1), ps.ZoneInfo("America/Chicago"))
    finally:
        await engine.dispose()
    by_platform = {r.platform: r for r in loaded}
    assert by_platform["bluesky"].story["interest"] == 5 and by_platform["bluesky"].story["outlet"] == "AP"
    assert by_platform["mastodon"].story is None


def test_a_news_post_s_story_becomes_feature_values():
    story = {"kind": "commentary", "topic": "Labor", "outlet": "AP", "band": "high", "hours": 30.0, "edited": False, "interest": 4}
    values = text.features_of(text="x", format_label="News link", author_field=None, image_count=0, hour=9, weekday=1,
                              story=story).values
    assert values["rating"] == "you rated 4" and values["outlet"] == "AP" and values["outlet_band"] == "outlets rated high"
    assert values["story_topic"] == "Labor" and values["post_kind"] == "commentary"
    assert values["speed"] == "over a day after the story" and values["edited"] == "in the model's words"
    unrated = text.story_values({"kind": "article", "band": None, "hours": 1.0, "interest": None, "edited": None})
    assert unrated == {"rating": "you had not rated", "outlet_band": "unrated outlets", "post_kind": "the shared link",
                       "speed": "within 3 hours of the story"}
    assert text.story_values(None) == {}
    plain = text.features_of(text="x", format_label="Text post", author_field=None, image_count=0, hour=9, weekday=1).values
    assert not set(plain) & set(unrated)  # a post that is not news has none of these


def test_the_story_groups_read_as_sentences():
    table = text.groups([(text.features_of(text="x", format_label=None, author_field=None, image_count=0, hour=9, weekday=1,
                                           story={"kind": "article", "interest": 5, "hours": 1.0}), 3.0)] * 10
                        + [(text.features_of(text="x", format_label=None, author_field=None, image_count=0, hour=9, weekday=1,
                                             story={"kind": "summary", "interest": 2, "hours": 40.0}), 1.0)] * 10)
    feats = text.features_of(text="x", format_label=None, author_field=None, image_count=0, hour=9, weekday=1,
                             story={"kind": "article", "interest": 5, "hours": 1.0})
    said = " | ".join(text.reasons(feats, table, limit=5))
    assert "Stories you rated 5 do well for you" in said and "Posting within 3 hours of the story works for you" in said
