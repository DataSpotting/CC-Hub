"""Regressions from a code review: each test names what used to go wrong."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import select

from curator import collection, database, drafting, posting
from curator.collection import collect_articles, search_days
from curator.collectors.base import CollectedArticle, CollectorError
from curator.droplet import DropletClient
from curator.models import Article, ArticleRating, PublishedPost, Source
from curator.scoring import OllamaClient, OllamaError
from curator.tests import test_posts_page
from curator.tests.conftest import NOW, fixture_bytes, make_source, mock_client
from curator.tests.fakes import FakeDroplet, ollama_json
from curator.tests.test_features import REDDIT_JSON
from curator.tests.test_posts_page import LOCAL, _draft, form, fresh
from curator.tests.test_search import GOOGLE_FEED

droplet = test_posts_page.droplet


# --- The draft form -------------------------------------------------------------


async def test_a_refused_approve_keeps_what_was_typed(web, session, droplet):
    # Commentary needs the story rated first; the words typed before that
    # refusal used to vanish with the page reload.
    post = await _draft(session, kind="commentary", text="")
    await web.post(f"/posts/{post.id}/approve",
                   data=form(kind="commentary", text="My careful words."), headers=LOCAL)
    kept = await fresh(session, post.id)
    assert (kept.status, kept.text) == ("draft", "My careful words.")
    assert droplet.submitted == []


async def test_a_refused_save_keeps_no_half_of_the_form(web, session, droplet):
    # The rating used to commit on its own before the rest of the form was checked.
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/save",
                              data=form(text="   ", interest="4", factuality="4"), headers=LOCAL)
    assert "error=" in response.headers["location"]
    assert (await session.scalars(select(ArticleRating))).all() == []


async def test_a_story_keeps_one_post_that_shares_its_link(web, session, droplet):
    first = await _draft(session)
    second = PublishedPost(article_id=first.article_id, idempotency_key=uuid.uuid4().hex,
                           status="draft", kind="summary", text="A summary, according to Reuters.",
                           platforms={"bluesky": {}})
    session.add(second)
    await session.commit()
    for action in ("save", "redraft"):
        response = await web.post(f"/posts/{second.id}/{action}", data=form(kind="article"), headers=LOCAL)
        assert "already+has+a+post" in response.headers["location"], action
        assert (await fresh(session, second.id)).kind == "summary"


# --- Drafting -------------------------------------------------------------------


async def test_an_unusable_redraft_keeps_the_draft_as_it_stood(session, settings):
    post = await _draft(session, text="My edited words, according to Reuters.")
    article = await session.get(Article, post.article_id)
    handler, _ = ollama_json("not json at all")
    async with mock_client(handler) as client:
        await drafting.draft_for_article(session, OllamaClient(client, settings), settings, article,
                                         await drafting.platform_rules(session, settings), post=post)
    kept = await fresh(session, post.id)
    assert kept.text == "My edited words, according to Reuters."
    assert "not usable" in kept.draft_note


async def test_a_failed_correction_round_keeps_the_first_draft(session, settings):
    post = await _draft(session)
    article = await session.get(Article, post.article_id)
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, json={"message": {"content": json.dumps(
                {"headline": "Rates held", "text": "The Fed held rates."})}})
        return httpx.Response(500, text="out of memory")

    async with mock_client(handler) as client:
        reply, problems = await drafting.write_draft(OllamaClient(client, settings), article, "Reuters", 300, [])
    assert reply is not None and reply.text == "The Fed held rates."
    assert any("according to Reuters" in p for p in problems)


# --- The droplet ----------------------------------------------------------------


def test_a_droplet_time_with_an_offset_is_converted_not_cut():
    assert posting._parse_time("2026-10-12T09:00:00-05:00") == datetime(2026, 10, 12, 14, 0)
    assert posting._parse_time("2026-10-12T14:00:00Z") == datetime(2026, 10, 12, 14, 0)
    assert posting._parse_time("2026-10-12T14:00:00") == datetime(2026, 10, 12, 14, 0)
    assert posting._parse_time("soon") is None


def test_a_reading_is_never_lost_to_an_answer_without_it():
    day1, day7 = {"checkpoint": 1, "likes": 4}, {"checkpoint": 7, "likes": 19}
    stored = {"bluesky": {"live": True, "readings": [day1, day7]},
              "mastodon": {"live": True, "readings": [day1]}}
    merged = posting._merge_metrics(
        stored, {"bluesky": {"live": False, "readings": [{"checkpoint": 7, "likes": 20}]}})
    assert merged["mastodon"] == stored["mastodon"], "a platform left out keeps its numbers"
    assert [r["likes"] for r in merged["bluesky"]["readings"]] == [4, 20]
    assert merged["bluesky"]["live"] is False


async def test_a_hand_off_the_droplet_calls_malformed_goes_back_to_draft(db, session, settings):
    configured = settings.model_copy(update={"droplet_url": "https://droplet.test", "curator_api_token": "tok"})
    fake = FakeDroplet()

    def handler(request):
        if request.url.path == "/api/curator/posts" and request.method == "POST":
            return httpx.Response(400, json={"error": "text must be a string"})
        return fake.handler(request)

    client = DropletClient(configured, transport=httpx.MockTransport(handler), sleep=fake.sleep)
    post = await _draft(session)
    post.status = "approved"
    await session.commit()
    report = await posting.send_posts(db, client, [post.id], follow_up=False, now=NOW)
    assert report.refused == [post.id] and report.waiting == []
    back = await fresh(session, post.id)
    assert (back.status, back.last_error) == ("draft", "text must be a string")


# --- Collecting -----------------------------------------------------------------


def test_a_search_covers_the_days_since_it_last_ran():
    assert search_days(NOW - timedelta(hours=4), NOW) == 1
    assert search_days(NOW - timedelta(days=2, hours=1), NOW) == 3
    assert search_days(NOW - timedelta(days=30), NOW) == collection.MAX_SEARCH_DAYS


async def test_a_search_after_a_weekend_off_asks_for_the_whole_gap(session, settings):
    source = await make_source(session, "Search: Fed", source_type="search", config={"query": "Fed"})
    source.last_checked = NOW - timedelta(days=2, hours=3)
    await session.commit()
    asked = []

    def handler(request):
        if request.url.host == "news.google.com":
            asked.append(parse_qs(urlsplit(str(request.url)).query)["q"][0])
            return httpx.Response(200, content=GOOGLE_FEED)
        return httpx.Response(404)

    async with mock_client(handler) as client:
        await collect_articles(session, client, settings, now=NOW)
    assert asked == ["Fed when:3d"]


async def test_a_source_that_breaks_unexpectedly_does_not_stop_the_others(session, settings, monkeypatch):
    await make_source(session, "Broken", config={"url": "https://broken.test/feed.xml"})
    await make_source(session, "Fine", config={"url": "https://fine.test/feed.xml"})
    real = collection.rss.fetch_feed

    async def fetch(client, url):
        if "broken" in url:
            raise RuntimeError("the parser fell over")
        return await real(client, url)

    monkeypatch.setattr(collection.rss, "fetch_feed", fetch)
    async with mock_client(lambda r: httpx.Response(200, content=fixture_bytes("feed.xml"))) as client:
        report = await collect_articles(session, client, settings, now=NOW)
    broken, fine = report.sources
    assert "the parser fell over" in broken.error
    assert fine.error is None and fine.result.stored > 0
    row = (await session.scalars(select(Source).where(Source.name == "Broken"))).one()
    assert "RuntimeError" in row.last_error


async def test_a_stage_that_breaks_does_not_stop_the_next(db, settings, monkeypatch):
    from curator import jobs

    async def broken(*args, **kwargs):
        raise RuntimeError("something unforeseen")

    monkeypatch.setattr(jobs, "collect_articles", broken)
    report = await jobs.run_cycle(settings, stages=("collect", "score"),
                                  transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    assert report.collection is None and report.scoring is not None
    assert any("collect stage failed" in n and "something unforeseen" in n for n in report.notes)


async def test_a_deleted_publisher_is_not_made_again_by_the_next_search(web, session):
    from curator.ingest import store_articles
    from curator.sources import delete_source, deleted_names

    search = await make_source(session, "Search: Fed", source_type="search", config={"query": "Fed"})

    def item(n):
        return CollectedArticle(title=f"Story {n}", url=f"https://spam.example/{n}", publisher="Spam Daily")

    await store_articles(session, search, [item(1)], now=NOW)
    await session.commit()
    spam = (await session.scalars(select(Source).where(Source.name == "Spam Daily"))).one()
    await delete_source(session, spam)
    result = await store_articles(session, search, [item(2)], now=NOW)
    await session.commit()
    assert (result.stored, result.skipped) == (0, 1)
    assert (await session.scalars(select(Source).where(Source.name == "Spam Daily"))).all() == []

    # Adding a source by that name is the way back.
    await web.post("/sources/add", data={"name": "Spam Daily", "source_type": "rss",
                                         "target": "https://spam.example/feed.xml"}, headers=LOCAL)
    session.expire_all()
    assert "Spam Daily" not in await deleted_names(session)


async def test_reddit_asks_for_one_token_per_run(settings):
    from curator.collectors.trend_feeds import fetch_subreddit

    configured = settings.model_copy(update={"reddit_client_id": "id", "reddit_client_secret": "secret"})
    tokens = []

    def handler(request):
        if request.url.path == "/api/v1/access_token":
            tokens.append(1)
            return httpx.Response(200, json={"access_token": "tok"})
        return httpx.Response(200, json=REDDIT_JSON)

    async with mock_client(handler) as client:
        await fetch_subreddit(client, "politics", configured)
        await fetch_subreddit(client, "news", configured)
    assert len(tokens) == 1


async def test_a_reddit_refusal_does_not_say_anonymous_when_an_app_was_used(settings):
    import pytest

    from curator.collectors.trend_feeds import fetch_subreddit

    configured = settings.model_copy(update={"reddit_client_id": "id", "reddit_client_secret": "secret"})
    async with mock_client(lambda r: httpx.Response(403)) as client:
        with pytest.raises(CollectorError) as caught:
            await fetch_subreddit(client, "politics", configured)
    assert "anonymous" not in str(caught.value) and "app token HTTP 403" in str(caught.value)


# --- Housekeeping and the schedule ------------------------------------------------


async def test_prune_runs_soon_after_start_up_not_a_day_later(settings):
    from curator.jobs import PRUNE_DELAY_MINUTES, CuratorScheduler

    scheduler = CuratorScheduler(settings)
    scheduler.start()
    try:
        first = scheduler.scheduler.get_job("prune").next_run_time
    finally:
        scheduler.shutdown()
    assert first - datetime.now(UTC) <= timedelta(minutes=PRUNE_DELAY_MINUTES)


async def test_prune_clears_photos_no_post_needs(session, media_folder):
    from curator.housekeeping import prune

    media_folder.mkdir(parents=True, exist_ok=True)
    old = (NOW - timedelta(days=2)).replace(tzinfo=UTC).timestamp()
    just_now = NOW.replace(tzinfo=UTC).timestamp()
    for name, when in (("orphan.png", old), ("fresh.png", just_now), ("rejected.png", old), ("draft.png", old)):
        (media_folder / name).write_bytes(b"\x89PNG\r\n\x1a\n")
        os.utime(media_folder / name, (when, when))

    turned_down = await _draft(session, title="Turned down", images=[{"file": "rejected.png", "media_id": None}],
                               created_at=NOW - timedelta(days=30))
    turned_down.status = "rejected"
    await _draft(session, title="Still a draft", images=[{"file": "draft.png", "media_id": None}],
                 created_at=NOW - timedelta(days=30))
    result = await prune(session, 14, now=NOW)

    assert sorted(p.name for p in media_folder.iterdir()) == ["draft.png", "fresh.png"]
    assert result.photos == 2
    kept = await fresh(session, turned_down.id)
    assert kept.images is None and kept.text, "its words stay; only the photo goes"


async def test_a_column_added_in_place_keeps_its_foreign_key(tmp_path):
    path = tmp_path / "curator.db"
    database.configure(f"sqlite+aiosqlite:///{path.as_posix()}")
    try:
        await database.init_db()
    finally:
        await database.dispose()

    # Rebuild ``sources`` as a database from before ratings had it.
    conn = sqlite3.connect(path)
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'sources'").fetchone()[0]
    kept = [line for line in sql.split("\n") if "outlet_rating_id" not in line]
    old_sql = re.sub(r",\s*\n\)", "\n)", "\n".join(kept))
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("DROP TABLE sources")
    conn.execute(old_sql)
    conn.commit()
    conn.close()

    database.configure(f"sqlite+aiosqlite:///{path.as_posix()}")
    try:
        changed = await database.init_db()
    finally:
        await database.dispose()
    assert "sources.outlet_rating_id" in changed
    conn = sqlite3.connect(path)
    keys = conn.execute("PRAGMA foreign_key_list(sources)").fetchall()
    conn.close()
    assert [(k[2], k[3], k[6]) for k in keys] == [("outlet_ratings", "outlet_rating_id", "SET NULL")]


# --- Drafting with Ollama on another machine ------------------------------------


async def test_draft_with_ollama_off_says_so_at_once_and_asks_nothing_else(web, session, monkeypatch):
    # The Draft button used to resolve the link and ask the droplet, then wait
    # on Ollama's connection for the whole two-minute timeout, before saying
    # anything. The web fixture's Ollama does not answer.
    from curator import web as web_module
    from curator.tests.conftest import make_article

    async def no_rules(db):
        raise AssertionError("the droplet should not be asked")

    monkeypatch.setattr(web_module, "_rules", no_rules)
    source = await make_source(session, "Wire")
    article = await make_article(session, source, "Rates held")
    article_id = article.id
    response = await web.post(f"/articles/{article_id}/draft", headers=LOCAL, data={"kind": "article"})
    assert response.status_code == 303
    assert "not+answering" in response.headers["location"]
    assert await session.scalar(select(PublishedPost).where(PublishedPost.article_id == article_id)) is None

    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/redraft", headers=LOCAL, data=form())
    assert "not+answering" in response.headers["location"]


async def test_ollama_gets_a_short_connect_timeout_and_a_reply_cap(settings):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content), timeout=request.extensions["timeout"])
        return httpx.Response(200, json={"message": {"content": "{}"}})

    async with mock_client(handler) as client:
        await OllamaClient(client, settings).chat([{"role": "user", "content": "hi"}], {})
    # An unreachable PC is known in seconds; the answer keeps its full time.
    assert seen["timeout"]["connect"] <= 10
    assert seen["timeout"]["read"] == settings.ollama_timeout_seconds
    # A model that drifts inside the schema stops, rather than running to the timeout.
    assert seen["options"]["num_predict"] > 0


async def test_a_slow_ollama_says_what_timed_out(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    async with mock_client(handler) as client:
        ollama = OllamaClient(client, settings)
        try:
            await ollama.chat([{"role": "user", "content": "hi"}], {})
        except OllamaError as exc:
            message = str(exc)
    assert "longer than" in message and ollama.model in message


async def test_a_platform_list_that_is_not_json_keeps_the_cached_rules(settings):
    from curator.droplet import DropletUnavailable

    configured = settings.model_copy(update={"droplet_url": "http://droplet.test",
                                             "curator_api_token": "t"})
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="<html>bad gateway</html>"))
    try:
        await DropletClient(configured, transport=transport).platforms()
    except DropletUnavailable as exc:
        assert "not JSON" in str(exc)
    else:
        raise AssertionError("a page that is not JSON must not pass as the platform list")
