"""Newsletter digests from the operator's PC: pulled, stored, kept private.

The PC is faked with ``httpx.MockTransport``; nothing here reaches a network.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from hub.curator import drafting, email_feed, posting, private
from hub.curator import web as web_module
from hub.curator.models import (
    Article,
    ArticleRating,
    PublishedPost,
    Topic,
)
from tests.curator.conftest import NOW, make_article, make_source, mock_client
from tests.curator.fakes import FakeDroplet

LOCAL = {"origin": "http://127.0.0.1:8001"}
TOKEN = "email-feed-token-0123456789"


@pytest.fixture
def on(settings):
    return settings.model_copy(update={
        "email_feed_url": "http://pc.test:8765", "email_feed_token": TOKEN, "email_max_pages": 5,
    })


def record(n, **over):
    data = {
        "id": f"AAMk{n}", "seq": n, "title": f"Issue {n}: the week in rail", "sender": "404 Media",
        "received_at": "2026-11-16T12:30:00Z", "link": f"https://outlook.office.com/mail/id/AAMk{n}",
        "summary": f"A summary of issue {n}. It has several sentences.",
        "key_points": ["one", "two", "three"], "topics": ["Business", "Sourdough"],
        "primary_topic": "Business", "read_priority": 4, "reason": "Covers a topic you rate.",
    }
    data.update(over)
    return data


class FakePC:
    """The PC's feed: a list of records served by cursor, as the contract says."""

    def __init__(self, records=(), token=TOKEN):
        self.records = list(records)
        self.token = token
        self.requests = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectTimeout("no route", request=request)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"detail": "no"})
        if request.url.path == "/ping":
            return httpx.Response(200, json={"ok": True, "latest_seq": max((r["seq"] for r in self.records), default=0)})
        after = int(request.url.params["after"])
        limit = int(request.url.params["limit"])
        todo = [r for r in self.records if r["seq"] > after]
        page = todo[:limit]
        return httpx.Response(200, json={
            "items": page, "next_after": page[-1]["seq"] if page else after, "more": len(todo) > limit})


async def pull(session, on, pc, **kw):
    async with mock_client(pc) as client:
        return await email_feed.collect_email(session, client, on, now=NOW, **kw)


async def count(session, model=Article):
    return await session.scalar(select(func.count()).select_from(model))


# --- parsing and mapping ---------------------------------------------------------


def test_parse_item_needs_the_required_fields():
    assert email_feed.parse_item(record(1)).title.startswith("Issue 1")
    for bad in ({"summary": ""}, {"title": ""}, {"sender": ""}, {"id": ""}, {"seq": "3"}, {"seq": True}):
        with pytest.raises(ValueError):
            email_feed.parse_item(record(1, **bad))
    with pytest.raises(ValueError):
        email_feed.parse_item("nope")


def test_item_url_is_the_link_or_a_synthetic_address_that_never_resolves():
    real = email_feed.parse_item(record(1))
    assert email_feed.item_url(real) == "https://outlook.office.com/mail/id/AAMk1"
    for link in (None, "javascript:alert(1)", "not a url", "ftp://x.test/a"):
        item = email_feed.parse_item(record(2, link=link))
        url = email_feed.item_url(item)
        assert url.startswith("https://email.invalid/404-media/")
    assert email_feed.item_url(email_feed.parse_item(record(2, link=None))) != email_feed.item_url(
        email_feed.parse_item(record(3, link=None)))


# --- pulling ---------------------------------------------------------------------


async def test_off_without_a_url(session, settings):
    pc = FakePC([record(1)])
    assert await pull(session, settings, pc) is None
    assert pc.requests == []


async def test_a_pull_stores_items_as_articles_of_an_email_source(session, on):
    session.add_all([Topic(name="Business"), Topic(name="Geopolitics")])
    await session.commit()
    pc = FakePC([record(1), record(2, sender="The New Republic", primary_topic="Sourdough")])
    report = await pull(session, on, pc)
    assert report.error is None and report.result.stored == 2

    rows = (await session.scalars(select(Article).order_by(Article.id))).unique().all()
    first, second = rows
    assert first.is_email and first.source.source_type == "email"
    assert first.item_ref == "AAMk1" and first.key_points == ["one", "two", "three"]
    assert first.topic.name == "Business"
    assert first.email_meta["reason"] == "Covers a topic you rate."
    assert first.content is None
    # A PC topic the curator lacks is not guessed at: no topic, the PC's word kept.
    assert second.topic is None
    assert second.email_meta["primary_topic"] == "Sourdough"
    assert second.source.name == "The New Republic" and second.source.outlet_rating_id is None


async def test_a_topic_map_setting_stands_in_for_a_missing_topic(session, on):
    session.add(Topic(name="Science and Technology"))
    await session.commit()
    mapped = on.model_copy(update={"email_topic_map": " sourdough = Science and Technology, junk, =x"})
    await pull(session, mapped, FakePC([record(1, primary_topic="Sourdough")]))
    article = (await session.scalars(select(Article))).unique().one()
    assert article.topic.name == "Science and Technology"
    assert article.email_meta["primary_topic"] == "Sourdough"
    assert email_feed.parse_topic_map("a=b, junk, =x, c=") == {"a": "b"}


async def test_pulling_again_does_nothing_twice_and_moves_the_cursor(session, on):
    pc = FakePC([record(1), record(2)])
    await pull(session, on, pc)
    again = await pull(session, on, pc)
    assert again.fetched == 0 and again.result.stored == 0
    assert await count(session) == 2
    # The second run asked only for what is new.
    assert pc.requests[-1].url.params["after"] == "2"

    pc.records.append(record(3))
    assert (await pull(session, on, pc)).result.stored == 1


async def test_a_page_read_twice_is_not_stored_twice(session, on):
    """A crash before the cursor moved: the same page comes again."""
    pc = FakePC([record(1)])
    await pull(session, on, pc)
    await email_feed.reset_cursor(session)
    report = await pull(session, on, pc)
    assert report.result.stored == 0 and report.result.skipped == 1
    assert await count(session) == 1


async def test_a_moved_message_with_a_new_link_is_still_the_same_item(session, on):
    pc = FakePC([record(1)])
    await pull(session, on, pc)
    await email_feed.reset_cursor(session)
    pc.records = [record(1, link="https://outlook.office.com/mail/id/MOVED")]
    assert (await pull(session, on, pc)).result.stored == 0
    assert await count(session) == 1


async def test_many_pages_are_pulled_up_to_the_limit(session, on):
    pc = FakePC([record(n) for n in range(1, 121)])
    report = await pull(session, on.model_copy(update={"email_max_pages": 2}), pc)
    assert report.result.stored == 100  # two pages of 50; the rest wait
    assert (await pull(session, on, pc)).result.stored == 20


async def test_a_bad_record_is_skipped_counted_and_passed(session, on):
    pc = FakePC([record(1), record(2, summary=""), record(3)])
    report = await pull(session, on, pc)
    assert report.error is None
    assert report.result.stored == 2 and report.result.skipped == 1
    # The cursor moved past the bad one: it is not retried every run.
    assert (await pull(session, on, pc)).fetched == 0


async def test_a_pc_that_is_off_fails_alone_and_loses_nothing(session, on):
    pc = FakePC([record(1)])
    pc.down = True
    report = await pull(session, on, pc)
    assert "did not answer" in report.error and await count(session) == 0
    state = await email_feed.get_state(session, email_feed.STATE_KEY)
    assert state["error"] and state.get("after", 0) == 0

    pc.down = False
    assert (await pull(session, on, pc)).result.stored == 1
    assert (await email_feed.get_state(session, email_feed.STATE_KEY))["error"] is None


async def test_a_wrong_token_is_said_plainly(session, on):
    report = await pull(session, on, FakePC([record(1)], token="other"))
    assert "refused the token" in report.error and await count(session) == 0


async def test_a_feed_that_restarted_is_not_silently_started_over(session, on):
    pc = FakePC([record(n) for n in range(1, 4)])
    await pull(session, on, pc)
    pc.records = [record(1)]  # the PC's file was rebuilt
    report = await pull(session, on, pc)
    assert "restarted" in report.error and "--reset-cursor" in report.error
    assert await count(session) == 3


async def test_a_redirect_or_odd_body_is_a_failed_pull_not_a_crash(session, on):
    def redirect(request):
        return httpx.Response(302, headers={"location": "http://evil.test/"})

    def junk(request):
        return httpx.Response(200, content=b"<html>not json</html>")

    for handler in (redirect, junk):
        async with mock_client(handler) as client:
            report = await email_feed.collect_email(session, client, on, now=NOW)
        assert report.error and await count(session) == 0


async def test_a_dry_run_writes_nothing(session, on):
    report = await pull(session, on, FakePC([record(1)]), dry_run=True)
    assert report.fetched == 1 and await count(session) == 0
    assert (await email_feed.get_state(session, email_feed.STATE_KEY)) == {}


async def test_a_source_name_an_rss_feed_has_is_not_taken_over(session, on):
    await make_source(session, "404 Media")
    await pull(session, on, FakePC([record(1)]))
    article = (await session.scalars(select(Article))).unique().one()
    assert article.source.name == "404 Media (email)" and article.source.source_type == "email"
    assert article.source.credit == "404 Media"


async def test_the_cycle_survives_a_dead_pc(db, settings, monkeypatch):
    from hub.curator.jobs import run_cycle

    on = settings.model_copy(update={"email_feed_url": "http://pc.test:8765", "email_feed_token": TOKEN})
    pc = FakePC([record(1)])
    pc.down = True
    report = await run_cycle(on, stages=("collect",), transport=httpx.MockTransport(pc))
    names = {s.name: s for s in report.collection.sources}
    assert "did not answer" in names["Email digests"].error


# --- never scored, never in the web's list, never folded ---------------------------


async def test_email_is_never_scored(session, on):
    from hub.curator import scoring

    await pull(session, on, FakePC([record(1)]))
    assert await scoring.eligible_pool(session) == []
    assert (await scoring.scoring_status(session)).unrated == 0


async def test_the_articles_list_leaves_email_out_and_the_email_view_has_only_email(web, session, on):
    source = await make_source(session, "Web Feed")
    await make_article(session, source, "A web story", fetched_at=NOW)
    await pull(session, on, FakePC([record(1)]))

    articles = (await web.get("/?days=0")).text
    assert "A web story" in articles and "Issue 1" not in articles
    email = (await web.get("/?feed=email")).text
    assert "Issue 1" in email and "A web story" not in email
    assert "Covers a topic you rate." in email and "<li>two</li>" in email


async def test_the_email_tab_and_counts(web, session, on, monkeypatch):
    monkeypatch.setattr(web_module, "get_settings", lambda: on)
    await pull(session, on, FakePC([record(1), record(2)]))
    page = (await web.get("/")).text
    assert 'href="/?feed=email"' in page
    assert "0 stored" in page  # the web's count leaves email out
    assert "2 stored" in (await web.get("/?feed=email")).text


async def test_no_email_tab_when_the_feed_is_off(web, settings, monkeypatch):
    monkeypatch.setattr(web_module, "get_settings", lambda: settings)
    assert 'href="/?feed=email"' not in (await web.get("/")).text


async def test_a_failed_pull_shows_on_the_email_page(web, session, on, monkeypatch):
    monkeypatch.setattr(web_module, "get_settings", lambda: on)
    pc = FakePC([record(1)])
    pc.down = True
    await pull(session, on, pc)
    page = (await web.get("/?feed=email")).text
    assert "Last pull failed" in page and "Nothing is lost" in page


async def test_email_text_is_escaped_and_a_missing_link_is_not_clickable(web, session, on):
    await pull(session, on, FakePC([
        record(1, title="<script>alert(1)</script>", summary="<img src=x onerror=alert(1)> hi",
               key_points=["<b>bold</b>"], link=None)]))
    page = (await web.get("/?feed=email")).text
    assert "<script>alert(1)" not in page and "<img src=x" not in page and "<b>bold</b>" not in page
    assert "email.invalid" not in page.split('<ol class="articles">')[1]


async def test_a_flagged_issue_is_marked(web, session, on):
    await pull(session, on, FakePC([record(1, suspected_injection=True)]))
    assert "possibly trying to instruct a model" in (await web.get("/?feed=email")).text


async def test_email_items_can_be_rated_and_show_in_for_you_but_not_the_web_list(web, session, on):
    from hub.curator import foryou
    from hub.curator.articles import ArticleFilters, list_articles

    await pull(session, on, FakePC([record(1), record(2)]))
    first, second = (await session.scalars(select(Article).order_by(Article.id))).unique().all()
    second.for_you = 80.0
    session.add(ArticleRating(article_id=first.id, interest=5, factuality=4, created_at=NOW))
    await session.commit()

    rows, _ = await list_articles(session, ArticleFilters(for_you="recent", days=0), now=NOW)
    assert [a.id for a in rows] == [second.id]
    rows, _ = await list_articles(session, ArticleFilters(days=0), now=NOW)
    assert rows == []

    liked = await foryou._rated(session)
    assert liked[0].text and "Issue 1" in liked[0].text and "summary of issue 1" in liked[0].text
    pool = await foryou._pool(session, NOW)
    assert pool[0].text and "summary of issue 2" in pool[0].text


def test_only_email_embeds_its_summary():
    assert foryou_embed("T", "S", True) == "T. S"
    assert foryou_embed("T", "S", False) is None
    assert foryou_embed("T", None, True) is None


def foryou_embed(*args):
    from hub.curator.foryou import embed_text

    return embed_text(*args)


async def test_email_is_never_folded_into_a_web_story(session, on):
    from hub.curator import stories

    web_source = await make_source(session, "Web Feed")
    await make_article(session, web_source, "Issue 1: the week in rail", fetched_at=NOW)
    await pull(session, on, FakePC([record(1)]))
    items = await stories._window(session, NOW - timedelta(days=3))
    assert [i.outlet for i in items] == ["Web Feed"]


# --- never postable ------------------------------------------------------------------


async def _email_article(session, on):
    await pull(session, on, FakePC([record(1)]))
    return (await session.scalars(select(Article))).unique().one()


@pytest.mark.parametrize("kind", ["article", "summary", "commentary"])
async def test_no_draft_button_works_on_an_email_item(web, session, on, kind, ollama_on):
    article = await _email_article(session, on)
    response = await web.post(f"/articles/{article.id}/draft", data={"kind": kind}, headers=LOCAL)
    assert response.status_code == 303 and "private" in response.headers["location"].lower().replace("+", " ")
    assert await count(session, PublishedPost) == 0


async def test_the_page_offers_no_draft_buttons_for_email(web, session, on):
    await _email_article(session, on)
    page = (await web.get("/?feed=email")).text
    assert "/draft" not in page and "Draft a post" not in page and "Make a meme" not in page


async def test_the_drafting_code_refuses_an_email_article_whatever_calls_it(session, on, settings):
    article = await _email_article(session, on)
    with pytest.raises(private.PrivateArticle):
        await drafting.blank_post(session, settings, article, {})
    with pytest.raises(private.PrivateArticle):
        await drafting.prepare_draft(None, settings, article, {})
    with pytest.raises(private.PrivateArticle):
        drafting._new_post(article, ["bluesky"], {})
    assert await count(session, PublishedPost) == 0


async def test_the_draft_stage_never_picks_an_email_item_even_if_it_were_scored(session, on):
    from hub.curator.models import ArticleScore

    article = await _email_article(session, on)
    session.add(ArticleScore(article_id=article.id, relevance=5, trend_boost=1.0, combined_score=99.0,
                             shelf_life="news", model_version="m", scored_at=NOW))
    await session.commit()
    assert await drafting.articles_to_draft(session, 65.0, 10) == []


async def _forced_post(session, article):
    post = PublishedPost(article_id=article.id, idempotency_key=uuid.uuid4().hex, status="approved",
                         text="x", platforms={"bluesky": {}}, kind="commentary")
    session.add(post)
    await session.commit()
    return post


async def test_a_post_about_an_email_item_cannot_be_checked_or_sent(db, session, on, settings):
    """Defence in depth: even a post row made by hand goes nowhere."""
    article = await _email_article(session, on)
    session.add(ArticleRating(article_id=article.id, interest=5, factuality=5, created_at=NOW))
    post = await _forced_post(session, article)
    post_id = post.id
    with pytest.raises(posting.EditRejected, match="private"):
        await posting.check_ready_to_send(session, post)

    droplet = FakeDroplet()
    configured = settings.model_copy(update={
        "droplet_url": "https://droplet.test", "curator_api_token": "tok", "droplet_wake_seconds": 10.0})
    report = await posting.send_posts(db, droplet.client(configured), [post_id], follow_up=False)
    assert report.queued == [] and report.refused == [post_id]
    assert droplet.submitted == []
    await session.refresh(post)
    assert post.status == "draft" and "private" in post.last_error


async def test_approving_a_post_about_an_email_item_is_refused(web, session, on, settings, monkeypatch):
    article = await _email_article(session, on)
    post = await _forced_post(session, article)
    post.status = "draft"
    await session.commit()
    configured = settings.model_copy(update={"droplet_url": "https://droplet.test", "curator_api_token": "tok"})
    fake = FakeDroplet()
    monkeypatch.setattr(web_module, "get_settings", lambda: configured)
    monkeypatch.setattr(web_module, "make_droplet", lambda: fake.client(configured))
    response = await web.post(f"/posts/{post.id}/approve", data={
        "text": "Hello", "hashtags": "", "topic": "", "platforms": ["bluesky"]}, headers=LOCAL)
    assert response.status_code == 303
    await session.refresh(post)
    assert post.status == "draft" and post.droplet_post_id is None
    assert fake.submitted == []


async def test_the_schema_upgrade_adds_the_email_columns_to_an_old_database(tmp_path):
    import sqlite3

    from hub.curator import database

    path = tmp_path / "old.db"
    maker = database.configure(f"sqlite+aiosqlite:///{path.as_posix()}")
    await database.init_db()
    await database.dispose()
    db = sqlite3.connect(path)
    db.execute("DROP INDEX IF EXISTS ix_articles_item_ref")
    db.execute("ALTER TABLE articles DROP COLUMN item_ref")
    db.execute("ALTER TABLE articles DROP COLUMN key_points")
    db.execute("ALTER TABLE articles DROP COLUMN email_meta")
    db.commit()
    db.close()
    database.configure(f"sqlite+aiosqlite:///{path.as_posix()}")
    await database.init_db()
    await database.dispose()
    columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(articles)")}
    assert {"item_ref", "key_points", "email_meta"} <= columns
    assert maker is not None


# --- the contract, field for field ------------------------------------------------------


def pc_record(**over):
    """A record exactly as the PC's feed serves it: these fields, in this order."""
    data = {
        "id": "AAMkADx1", "seq": 7, "link": "https://outlook.office365.com/owa/?ItemID=AAMkADx1&exvsurl=1&viewmodel=ReadMessageItem",
        "title": "The week in rail", "sender": "The New Republic", "received_at": "2026-11-16T12:30:00+00:00",
        "summary": "Rail unions and the carriers reached a deal.", "key_points": ["a", "b", "c"],
        "topics": ["Business", "National Politics"], "primary_topic": "National Politics",
        "read_priority": 3, "reason": "Labor policy.", "suspected_injection": False,
    }
    data.update(over)
    return data


def test_the_pcs_exact_field_list_parses():
    item = email_feed.parse_item(pc_record())
    assert (item.id, item.seq, item.sender, item.read_priority) == ("AAMkADx1", 7, "The New Republic", 3)
    assert item.received_at.isoformat() == "2026-11-16T12:30:00" and not item.suspected_injection
    assert email_feed.item_url(item).startswith("https://outlook.office365.com/owa/")
    oldest = email_feed.parse_item(pc_record(link=None, seq=1))
    assert email_feed.item_url(oldest).startswith("https://email.invalid/")


async def test_a_400_from_the_pc_is_a_failed_pull_that_says_so(session, on):
    def handler(request):
        return httpx.Response(400, json={"detail": "bad limit"})

    async with mock_client(handler) as client:
        report = await email_feed.collect_email(session, client, on, now=NOW)
    assert "answered 400" in report.error and await count(session) == 0


async def test_the_pull_asks_within_the_pcs_limits(session, on):
    pc = FakePC([pc_record(seq=n, id=f"id{n}") for n in range(1, 4)])
    await pull(session, on, pc)
    items = [r for r in pc.requests if r.url.path == "/items"]
    assert items and all(1 <= int(r.url.params["limit"]) <= 200 for r in items)
    assert all(r.method == "GET" for r in pc.requests)


def test_the_feed_token_must_be_its_own_secret(settings):
    base = settings.model_copy(update={"curator_api_token": "api-token-xyz", "metrics_api_token": "metrics-abc"})
    assert not [p for p in base.model_copy(update={"email_feed_token": "feed-own-secret"}).serve_problems()
                if "EMAIL_FEED_TOKEN" in p]
    for clash in ("api-token-xyz", "metrics-abc"):
        problems = base.model_copy(update={"email_feed_token": clash}).serve_problems()
        assert any("EMAIL_FEED_TOKEN" in p for p in problems)


# --- pull times: only after the PC's digest runs ------------------------------------------


def test_pull_times_parse_sort_and_refuse_nonsense():
    from datetime import time

    from hub.curator.config import parse_pull_times

    assert parse_pull_times("") is None and parse_pull_times(None) is None
    assert parse_pull_times(" 20:30, 7:00 ,20:30") == [time(7, 0), time(20, 30)]
    for bad in ("25:00", "07:60", "noon", "07:00,", "07-00"):
        with pytest.raises(ValueError):
            parse_pull_times(bad)


async def test_the_scheduler_pulls_at_the_set_times_and_not_without_them(settings):
    from hub.curator import jobs

    set_times = settings.model_copy(update={"email_pull_times": "07:00, 20:30"})
    scheduler = jobs.CuratorScheduler(set_times)
    scheduler.start()
    try:
        first, second = (scheduler.scheduler.get_job(f"email-pull-{i}") for i in (0, 1))
        assert "hour='7'" in str(first.trigger) and "minute='0'" in str(first.trigger)
        assert "hour='20'" in str(second.trigger) and "minute='30'" in str(second.trigger)
        assert str(first.trigger.timezone) == set_times.app_timezone
    finally:
        scheduler.shutdown()
    plain = jobs.CuratorScheduler(settings)
    plain.start()
    try:
        assert plain.scheduler.get_job("email-pull-0") is None
    finally:
        plain.shutdown()


async def test_the_scheduled_cycle_leaves_email_to_the_pull_times(settings, monkeypatch):
    from hub.curator import jobs

    seen = []

    async def fake_cycle(self, stages=jobs.ALL_STAGES, *, window=False, email=True):
        seen.append(email)

    monkeypatch.setattr(jobs.CuratorScheduler, "cycle", fake_cycle)
    await jobs.CuratorScheduler(settings).scheduled_cycle()
    await jobs.CuratorScheduler(settings.model_copy(update={"email_pull_times": "07:00"})).scheduled_cycle()
    assert seen == [True, False]


async def test_a_cycle_without_email_never_asks_the_pc_and_a_named_one_does(db, on):
    from hub.curator import jobs

    pc = FakePC([record(1)])
    quiet = await jobs.run_cycle(on, stages=("collect",), email=False, transport=httpx.MockTransport(pc))
    assert pc.requests == [] and "Email digests" not in [s.name for s in quiet.collection.sources]
    asked = await jobs.run_cycle(on, stages=("collect",), transport=httpx.MockTransport(pc))
    assert pc.requests and "Email digests" in [s.name for s in asked.collection.sources]


async def test_a_scheduled_pull_stores_items_and_a_dead_pc_is_quiet(db, session, on):
    from hub.curator import jobs

    pc = FakePC([record(1)])
    report = await jobs.run_email_pull(on, transport=httpx.MockTransport(pc))
    assert report.result.stored == 1 and await count(session) == 1
    pc.down = True
    pc.records.append(record(2))
    dead = await jobs.run_email_pull(on, transport=httpx.MockTransport(pc))
    assert "did not answer" in dead.error and await count(session) == 1
    pc.down = False
    assert (await jobs.run_email_pull(on, transport=httpx.MockTransport(pc))).result.stored == 1
    assert await jobs.run_email_pull(on.model_copy(update={"email_feed_url": ""})) is None


async def test_the_email_page_says_when_it_pulls(web, session, on, monkeypatch):
    set_times = on.model_copy(update={"email_pull_times": "07:00, 20:30"})
    monkeypatch.setattr(web_module, "get_settings", lambda: set_times)
    assert "Pulled at 07:00, 20:30 each day" in (await web.get("/?feed=email")).text


async def test_each_way_the_pc_can_fail_to_answer_says_which(session, on):
    def connect_timeout(request):
        raise httpx.ConnectTimeout("dropped", request=request)

    def read_timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    said = {}
    for name, handler in (("off", connect_timeout), ("slow", read_timeout), ("stopped", refused)):
        async with mock_client(handler) as client:
            said[name] = (await email_feed.collect_email(session, client, on, now=NOW)).error
    assert "did not answer at pc.test:8765" in said["off"] and "asleep" in said["off"]
    assert "accepted the call" in said["slow"] and "busy" in said["slow"]
    assert "Nothing is listening at pc.test:8765" in said["stopped"] and "not running" in said["stopped"]
    assert TOKEN not in " ".join(said.values())


# --- For you: newsletters only ---------------------------------------------------------


async def _for_you_mix(session, on):
    web_source = await make_source(session, "Web Feed")
    web_story = await make_article(session, web_source, "A web story", fetched_at=NOW)
    web_story.for_you = 90.0
    await pull(session, on, FakePC([record(1)]))
    newsletter = (await session.scalars(select(Article).where(Article.item_ref == "AAMk1"))).unique().one()
    newsletter.for_you = 80.0
    await session.commit()
    return web_story, newsletter


async def test_for_you_can_show_only_newsletters(session, on):
    from hub.curator.articles import ArticleFilters, list_articles

    web_story, newsletter = await _for_you_mix(session, on)
    both, _ = await list_articles(session, ArticleFilters(for_you="recent", days=0), now=NOW)
    only, total = await list_articles(
        session, ArticleFilters(for_you="recent", for_you_email=True, days=0), now=NOW)
    assert {a.id for a in both} == {web_story.id, newsletter.id}
    assert [a.id for a in only] == [newsletter.id] and total == 1


async def test_the_for_you_page_has_a_newsletters_only_filter(web, session, on, monkeypatch):
    monkeypatch.setattr(web_module, "get_settings", lambda: on)
    await _for_you_mix(session, on)

    everything = (await web.get("/?feed=for-you&days=0")).text
    assert "A web story" in everything and "Issue 1" in everything
    assert "Newsletters only" in everything and "All sources" in everything

    only = (await web.get("/?feed=for-you&only=email&days=0")).text
    assert "Issue 1" in only and "A web story" not in only
    # The filter survives switching view and searching.
    assert "view=older&amp;only=email" in only
    assert 'name="only" value="email"' in only


async def test_the_filter_is_offered_only_when_email_is_set_up(web, session, settings, monkeypatch):
    monkeypatch.setattr(web_module, "get_settings", lambda: settings)
    assert "Newsletters only" not in (await web.get("/?feed=for-you")).text


async def test_only_newsletters_is_ignored_outside_for_you(web, session, on, monkeypatch):
    monkeypatch.setattr(web_module, "get_settings", lambda: on)
    await _for_you_mix(session, on)
    page = (await web.get("/?only=email&days=0")).text
    assert "A web story" in page and "Issue 1" not in page
