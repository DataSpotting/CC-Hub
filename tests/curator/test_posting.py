"""Phase 2: drafting, sending to the droplet, and reading back how it went."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select, text

from hub.curator import database, drafting, posting
from hub.curator.models import ArticleRating, ArticleScore, PublishedPost, Topic
from hub.curator.scoring import OllamaClient
from tests.curator.conftest import NOW, make_article, make_source, mock_client
from tests.curator.fakes import FakeDroplet, ollama_json


@pytest.fixture
def posting_settings(settings):
    return settings.model_copy(update={
        "droplet_url": "https://droplet.test",
        "curator_api_token": "tok",
        "droplet_wake_seconds": 10.0,
    })


def rules(settings):
    return {
        "bluesky": drafting.PlatformRule("bluesky", 300, "post"),
        "mastodon": drafting.PlatformRule("mastodon", 500, "post"),
        "facebook": drafting.PlatformRule("facebook", None, "comment"),
        "threads": drafting.PlatformRule("threads", 500, "comment"),
    }


async def _scored(session, title="Fed holds rates", score=80.0, *, topic=None, attribution="Reuters"):
    source = await make_source(session, f"Src {uuid.uuid4().hex[:6]}")
    source.attribution = attribution
    article = await make_article(session, source, title, url=f"https://news.test/{uuid.uuid4().hex[:8]}")
    if topic is not None:
        article.topic_id = topic.id
    session.add(ArticleScore(article_id=article.id, relevance=5,
                             combined_score=score, model_version="m", scored_at=NOW))
    await session.commit()
    return article


async def fresh(session, post_id):
    """The row as the database has it now, not the copy this session loaded."""
    return await session.get(PublishedPost, post_id, populate_existing=True)


GOOD = {"headline": "Fed holds", "text": "The Fed held rates steady on Wednesday, according to Reuters."}


# --- tags, budget, attribution ------------------------------------------------


def test_tags_come_from_the_topic():
    topic = Topic(name="Federal Reserve Policy", category="Economy",
                  hashtags=["Economy", "#FederalReserve"], threads_topic="Economy")
    assert drafting.post_tags(topic) == (["Economy", "FederalReserve"], "Economy")


def test_tags_fall_back_to_category_then_news():
    derived = Topic(name="Texas News", category="Local")
    assert drafting.post_tags(derived) == (["Local", "TexasNews"], "Local")
    assert drafting.post_tags(None) == (["News"], "News")


def test_budget_counts_the_link_only_where_it_sits_in_the_post(settings):
    r = rules(settings)
    link = "https://example.com/" + "x" * 80  # 100 characters
    assert drafting.text_budget(link, ["bluesky"], r) == 300 - 100 - 2
    assert drafting.text_budget(link, ["mastodon"], r) == 500 - 23 - 2
    # Facebook and Threads carry the link in a comment: it costs nothing.
    assert drafting.text_budget(link, ["facebook", "threads"], r) == 500
    assert drafting.text_budget(link, ["bluesky", "threads"], r) == 198


async def test_link_in_comment_only_where_configured_and_supported(session, settings):
    got = await drafting.platform_rules(
        session, settings.model_copy(update={"link_in_comment_platforms": "facebook,bluesky"})
    )
    assert got["facebook"].link_placement == "comment"
    assert got["bluesky"].link_placement == "post"  # cannot comment
    assert got["threads"].link_placement == "post"  # not asked for


async def test_bluesky_link_card_only_once_the_droplet_offers_it(session, settings):
    # Nothing fetched yet, or a droplet from before cards: the link stays in
    # the text and is counted there.
    before = await drafting.platform_rules(session, settings)
    assert before["bluesky"].link_placement == "post"

    fetched = {"platforms": [{"name": "bluesky", "max_text_length": 300,
                              "supports_link_comment": True, "supports_link_card": True}]}
    after = await drafting.platform_rules(session, settings, fetched)
    assert after["bluesky"].link_placement == "card"
    link = "https://example.com/" + "x" * 80
    assert drafting.link_cost("bluesky", link, after["bluesky"]) == 0
    assert drafting.text_budget(link, ["bluesky"], after) == 300
    # Cached for the next page load, which has no fresh answer.
    assert (await drafting.platform_rules(session, settings))["bluesky"].link_placement == "card"

    off = settings.model_copy(update={"link_card_platforms": ""})
    assert (await drafting.platform_rules(session, off))["bluesky"].link_placement == "post"


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        ({"headline": "h", "text": "The Fed held rates."}, 'according to Reuters'),
        ({"headline": "h", "text": "Held, according to Reuters. https://x.com"}, "link"),
        ({"headline": "h", "text": "Held, according to Reuters. #Fed"}, "hashtags"),
        ({"headline": "h", "text": "x" * 400 + " according to Reuters"}, "characters"),
    ],
)
def test_draft_problems(reply, problem):
    problems = drafting.draft_problems(drafting.DraftReply(**reply), "Reuters", 300)
    assert any(problem in p for p in problems)


def test_attribution_check_ignores_case_and_spacing():
    reply = drafting.DraftReply("h", "Held steady,  According to   reuters.")
    assert drafting.draft_problems(reply, "Reuters", 300) == []


# --- drafting -----------------------------------------------------------------


async def test_drafts_are_written_for_high_scores_only(session, settings):
    topic = Topic(name="Federal Reserve Policy", category="Economy",
                  hashtags=["Economy", "FederalReserve"], threads_topic="Economy")
    session.add(topic)
    await session.commit()
    high = await _scored(session, "High", 80, topic=topic)
    await _scored(session, "Low", 40)
    handler, seen = ollama_json(GOOD)

    async with mock_client(handler) as client:
        report = await drafting.draft_pending(
            session, OllamaClient(client, settings), settings, rules(settings)
        )

    assert report.drafted == 1
    post = await session.scalar(select(PublishedPost))
    assert post.article_id == high.id
    assert post.status == "draft"
    assert post.text == GOOD["text"]
    assert post.hashtags == ["Economy", "FederalReserve"]
    assert post.topic == "Economy"
    assert post.draft_note is None
    assert post.platforms["facebook"] == {"link_placement": "comment"}
    assert post.platforms["bluesky"] == {"link_placement": "post"}
    assert 'according to Reuters' in seen[0]["messages"][0]["content"]


async def test_missing_attribution_gets_one_retry_then_a_note(session, settings):
    await _scored(session)
    bad = {"headline": "h", "text": "The Fed held rates steady."}
    handler, seen = ollama_json(bad, bad)

    async with mock_client(handler) as client:
        report = await drafting.draft_pending(
            session, OllamaClient(client, settings), settings, rules(settings)
        )

    assert len(seen) == 2  # asked once more, with the reason
    assert "according to Reuters" in seen[1]["messages"][-1]["content"]
    assert report.flagged == 1
    post = await session.scalar(select(PublishedPost))
    assert "according to Reuters" in post.draft_note
    assert post.text == bad["text"]  # kept as written, never patched


async def test_a_retry_that_fixes_it_leaves_no_note(session, settings):
    await _scored(session)
    handler, _ = ollama_json({"headline": "h", "text": "Rates held."}, GOOD)
    async with mock_client(handler) as client:
        await drafting.draft_pending(session, OllamaClient(client, settings), settings,
                                     rules(settings))
    post = await session.scalar(select(PublishedPost))
    assert post.draft_note is None
    assert post.text == GOOD["text"]


async def test_an_article_is_drafted_once(session, settings):
    await _scored(session)
    handler, seen = ollama_json(GOOD)
    async with mock_client(handler) as client:
        ollama = OllamaClient(client, settings)
        await drafting.draft_pending(session, ollama, settings, rules(settings))
        again = await drafting.draft_pending(session, ollama, settings, rules(settings))
    assert again.drafted == 0
    assert len(seen) == 1


async def test_approved_edits_become_style_examples(session, settings):
    article = await _scored(session)
    session.add(PublishedPost(article_id=article.id, idempotency_key="k-old", status="posted",
                              text="My own words, according to Reuters.", approved_at=NOW))
    await session.commit()
    await _scored(session, "Another")
    handler, seen = ollama_json(GOOD)
    async with mock_client(handler) as client:
        await drafting.draft_pending(session, OllamaClient(client, settings), settings,
                                     rules(settings))
    assert "My own words, according to Reuters." in seen[0]["messages"][0]["content"]


# --- sending ------------------------------------------------------------------


async def _approved(session, *, status="sending", platforms=None):
    article = await _scored(session)
    post = PublishedPost(
        article_id=article.id, idempotency_key=uuid.uuid4().hex, status=status,
        text=GOOD["text"], hashtags=["Economy"], topic="Economy", approved_at=NOW,
        platforms=platforms or {"bluesky": {"link_placement": "post"},
                                "facebook": {"link_placement": "comment"}},
    )
    session.add(post)
    await session.commit()
    return post


async def test_send_wakes_waits_then_submits(db, session, posting_settings):
    post = await _approved(session)
    post_id = post.id
    fake = FakeDroplet()
    report = await posting.send_posts(db, fake.client(posting_settings), [post_id],
                                      follow_up=False)

    assert report.queued == [post_id]
    assert fake.calls[:3] == ["GET /health", "sleep 10", "POST /api/curator/posts"]
    sent = fake.submitted[0]
    assert sent["link"].startswith("https://news.test/")
    assert sent["source"] == "Reuters"
    assert sent["hashtags"] == ["Economy"]
    assert sent["platforms"]["facebook"] == {"link_placement": "comment"}
    post = await fresh(session, post_id)
    assert post.status == "queued"
    assert post.droplet_post_id == 100


async def test_a_batch_wakes_the_droplet_once(db, session, posting_settings):
    ids = [(await _approved(session)).id for _ in range(3)]
    fake = FakeDroplet()
    await posting.send_posts(db, fake.client(posting_settings), ids, follow_up=False)
    assert fake.calls.count("GET /health") == 1
    assert fake.calls.count("sleep 10") == 1
    assert fake.calls.count("POST /api/curator/posts") == 3


async def test_an_unreachable_droplet_leaves_posts_waiting(db, session, posting_settings):
    post = await _approved(session)
    post_id = post.id
    fake = FakeDroplet(down=True)
    report = await posting.send_posts(db, fake.client(posting_settings), [post_id])
    assert report.waiting == [post_id]
    assert fake.submitted == []  # a failed wake never submits
    post = await fresh(session, post_id)
    assert post.status == "approved"
    assert "Waiting for the droplet" in post.last_error


async def test_the_unreachable_message_names_the_address_but_not_the_token(
    db, session, posting_settings
):
    post = await _approved(session)
    post_id = post.id
    fake = FakeDroplet(down=True)
    await posting.send_posts(db, fake.client(posting_settings), [post_id])
    post = await fresh(session, post_id)
    assert "https://droplet.test" in post.last_error
    assert posting_settings.curator_api_token not in post.last_error


async def test_a_refusal_sends_it_back_to_draft_with_reasons(db, session, posting_settings):
    post = await _approved(session)
    post_id = post.id
    fake = FakeDroplet(refuse={"bluesky": "text is 320 characters, limit is 300."})
    report = await posting.send_posts(db, fake.client(posting_settings), [post_id])
    assert report.refused == [post_id]
    post = await fresh(session, post_id)
    assert post.status == "draft"
    assert "bluesky: text is 320 characters" in post.last_error


async def test_a_resend_reuses_the_key_and_cannot_post_twice(db, session, posting_settings):
    post = await _approved(session)
    post_id, key = post.id, post.idempotency_key
    fake = FakeDroplet()
    client = fake.client(posting_settings)
    await posting.send_posts(db, client, [post_id], follow_up=False)
    # As if the answer had been lost: send it again.
    await session.execute(text("UPDATE published_posts SET status='approved' WHERE id=:i"),
                          {"i": post_id})
    await session.commit()
    await posting.send_posts(db, client, [post_id], follow_up=False)
    assert [b["idempotency_key"] for b in fake.submitted] == [key]
    assert len(fake.posts) == 1


async def test_sync_sends_waiting_posts_and_reads_back_results(db, session, posting_settings):
    post = await _approved(session, status="approved")
    post_id = post.id
    fake = FakeDroplet()
    report = await posting.sync(db, fake.client(posting_settings))
    assert report.sent.queued == [post_id]
    assert report.still_queued == 0
    post = await fresh(session, post_id)
    assert post.status == "posted"
    assert post.results["platforms"]["facebook"]["link_comment"] == "ok: c1"
    assert post.posted_at is not None


async def test_follow_up_polls_until_posted(db, session, posting_settings):
    post = await _approved(session)
    post_id = post.id
    fake = FakeDroplet()
    await posting.send_posts(db, fake.client(posting_settings), [post_id])
    assert (await fresh(session, post_id)).status == "posted"
    assert "sleep 5" in fake.calls


async def test_reject_can_count_as_a_low_rating(session):
    post = await _approved(session, status="draft")
    await posting.reject(session, post, "Just a rumour", not_newsworthy=True)
    rating = await session.scalar(select(ArticleRating))
    assert (rating.interest, rating.feedback_text) == (2, "Not worth posting: Just a rumour")
    assert post.status == "rejected"


async def test_reject_without_the_tick_leaves_ratings_alone(session):
    post = await _approved(session, status="draft")
    await posting.reject(session, post, "Wording", not_newsworthy=False)
    assert await session.scalar(select(func.count(ArticleRating.id))) == 0


def test_parse_hashtags():
    assert posting.parse_hashtags("#Economy, FederalReserve #fed #Economy") == [
        "Economy", "FederalReserve", "fed"]
    assert posting.parse_hashtags("  ") == []


def test_edits_are_validated():
    post = PublishedPost(idempotency_key="k")
    with pytest.raises(posting.EditRejected):
        posting.apply_edits(post, text="  ", hashtags="", topic="", platforms=["bluesky"],
                            link_placement={})
    with pytest.raises(posting.EditRejected):
        posting.apply_edits(post, text="Hi", hashtags="", topic="", platforms=[],
                            link_placement={})


# --- the schema upgrade on a Phase 1 database ----------------------------------


async def test_upgrade_adds_new_columns_to_a_phase_one_database(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    url = f"sqlite+aiosqlite:///{(tmp_path / 'old.db').as_posix()}"
    old = create_async_engine(url)
    async with old.begin() as conn:
        # The Phase 1 shape of the tables that have since grown.
        await conn.execute(text(
            "CREATE TABLE sources (id INTEGER PRIMARY KEY, name VARCHAR(255) UNIQUE NOT NULL,"
            " source_type VARCHAR(20) NOT NULL, config JSON, credibility FLOAT NOT NULL,"
            " is_active BOOLEAN NOT NULL, last_checked DATETIME, last_error TEXT,"
            " created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)"))
        await conn.execute(text(
            "INSERT INTO sources (name, source_type, credibility, is_active)"
            " VALUES ('NPR World', 'rss', 0.85, 1)"))
        await conn.execute(text(
            "CREATE TABLE published_posts (id INTEGER PRIMARY KEY, article_id INTEGER,"
            " headline VARCHAR(500), body TEXT, platforms JSON,"
            " idempotency_key VARCHAR(64) UNIQUE NOT NULL, droplet_post_id INTEGER,"
            " status VARCHAR(20) NOT NULL, posted_at DATETIME, metrics JSON,"
            " metrics_updated_at DATETIME,"
            " created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)"))
    await old.dispose()

    database.configure(url)
    try:
        added = await database.init_db()
        assert "sources.attribution" in added
        assert "published_posts.text" in added
        assert "published_posts.draft_note" in added
        again = await database.init_db()
        assert again == []  # idempotent
        async with database.sessionmaker()() as session:
            name = await session.scalar(text("SELECT name FROM sources"))
            assert name == "NPR World"  # data kept
            indexes = (await session.execute(text("PRAGMA index_list('published_posts')"))).all()
            assert any(row[1] == "ix_published_posts_status" for row in indexes)
    finally:
        await database.dispose()


async def test_seed_fills_new_fields_on_old_rows_without_overwriting(session, settings):
    from hub.curator.models import Source
    from hub.curator.seed import seed

    session.add(Source(name="NPR World", source_type="rss", config={"url": "https://x.test/f"},
                       credibility=0.9, is_active=True))
    session.add(Topic(name="Texas News", category="Local", threads_topic="Houston"))
    await session.commit()
    await seed(session, settings)
    npr = await session.scalar(select(Source).where(Source.name == "NPR World"))
    texas = await session.scalar(select(Topic).where(Topic.name == "Texas News"))
    assert npr.attribution == "NPR"
    assert npr.credibility == 0.9  # the operator's value stays
    assert texas.hashtags == ["Texas", "TexasNews"]
    assert texas.threads_topic == "Houston"  # the operator's value stays

