"""Draining the scoring queue, recording why an article was not scored, scoring one by hand."""

from __future__ import annotations

from datetime import timedelta

import httpx
from sqlalchemy import func, select

from curator import web as web_module
from curator.models import Article, ArticleScore, Topic
from curator.scoring import (
    OllamaClient,
    pick_batch,
    score_pending,
    scoring_status,
    unscored_reason,
)
from curator.tests.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    mock_client,
)
from curator.tests.test_scoring import GOOD, ollama_replying

LOCAL = {"origin": "http://127.0.0.1:8001"}


async def _many(session, source, n, *, days_old=0, tag="Story"):
    return [
        await make_article(session, source, f"{tag} {i}", fetched_at=NOW - timedelta(days=days_old, minutes=i))
        for i in range(n)
    ]


async def test_one_run_takes_batches_until_nothing_is_left_whatever_the_age(session, settings):
    source = await make_rated_source(session)
    await _many(session, source, 7)
    await _many(session, source, 3, days_old=9, tag="Old")  # old stories are scored too
    handler, requests = ollama_replying(GOOD)
    async with mock_client(handler) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=4,
                                     drain=True, now=NOW)
    assert report.scored == 10 and len(requests) == 10
    assert await session.scalar(select(func.count(ArticleScore.id))) == 10
    assert (await scoring_status(session)).waiting == 0


async def test_without_drain_it_is_still_one_batch(session, settings):
    source = await make_rated_source(session)
    await _many(session, source, 7)
    handler, requests = ollama_replying(GOOD)
    async with mock_client(handler) as client:
        await score_pending(session, OllamaClient(client, settings), limit=4, now=NOW)
    assert len(requests) == 4


async def test_an_ollama_failure_is_marked_and_goes_first_next_run(session, settings):
    source = await make_rated_source(session)
    articles = await _many(session, source, 3)
    oldest = articles[-1]  # the oldest is last in newest-first order
    state = {"down": True}

    def handler(request):
        if state["down"]:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"message": {"content": __import__("json").dumps(GOOD)}})

    async with mock_client(handler) as client:
        ollama = OllamaClient(client, settings)
        report = await score_pending(session, ollama, limit=10, drain=True, now=NOW)
        assert (report.scored, report.unavailable) == (0, 3)
        marked = (await session.scalars(select(Article).where(Article.score_error_kind == "ollama"))).all()
        assert len(marked) == 3 and all(a.score_failures == 1 for a in marked)

        # A fresh, newer article arrives while Ollama was down...
        await make_article(session, source, "Brand new", fetched_at=NOW + timedelta(hours=1))
        await session.rollback()
        pool = (await session.scalars(select(Article).order_by(Article.id))).unique().all()
        batch = pick_batch([a for a in pool if a.score_error_kind == "ollama"] + [pool[-1]], 1)
        assert batch[0].score_error_kind == "ollama"  # ...but the failed one still goes first

        state["down"] = False
        again = await score_pending(session, ollama, limit=10, drain=True, now=NOW)
    assert again.scored == 4
    await session.rollback()
    done = await session.get(Article, oldest.id)
    assert done.score_error_kind is None and done.score_failures == 0


async def test_three_ollama_failures_in_a_row_stop_the_run_and_mark_only_those(session, settings):
    source = await make_rated_source(session)
    await _many(session, source, 6)

    def handler(request):
        raise httpx.ConnectError("refused")

    async with mock_client(handler) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10,
                                     drain=True, now=NOW)
    assert report.unavailable == 3 and "Is it running" in report.stopped
    assert await session.scalar(
        select(func.count(Article.id)).where(Article.score_error_kind == "ollama")) == 3


async def test_an_unusable_reply_does_not_stop_the_run_and_is_tried_again_last(session, settings):
    source = await make_rated_source(session)
    bad, *_rest = await _many(session, source, 3)  # `bad` is the newest, so first in line
    bad_id = bad.id
    replies = ["not json", GOOD, GOOD]
    sent = []

    def handler(request):
        import json
        sent.append(1)
        content = replies.pop(0) if replies else json.dumps(GOOD)
        content = content if isinstance(content, str) else json.dumps(content)
        return httpx.Response(200, json={"message": {"content": content}})

    async with mock_client(handler) as client:
        ollama = OllamaClient(client, settings)
        report = await score_pending(session, ollama, limit=1, drain=True, now=NOW)
        # Never re-picked within the run: three articles, three requests.
        assert (report.rejected, report.scored, len(sent)) == (1, 2, 3)
        await session.rollback()
        failed = await session.get(Article, bad_id)
        assert failed.score_error_kind == "reply" and failed.score_failures == 1
        assert "reply" in unscored_reason(failed).text.lower()

        # Next run it is retried -- after any fresh article.
        fresh = await make_article(session, source, "Fresh", fetched_at=NOW + timedelta(hours=2))
        await session.rollback()
        pool = (await session.scalars(select(Article).where(Article.id.in_([bad_id, fresh.id])))).unique().all()
        assert [a.title for a in pick_batch(pool, 2)] == ["Fresh", "Story 0"]


async def test_the_reason_for_every_kind_of_unscored_article(session):
    rated = await make_rated_source(session, "Rated")
    unrated = await make_source(session, "Nobody Knows")
    waiting = await make_article(session, rated, "Waiting")
    original = await make_article(session, rated, "Original")
    dup = await make_article(session, rated, "Copy", duplicate_of_id=original.id)
    nobody = await make_article(session, unrated, "Unrated story")
    ids = [a.id for a in (waiting, dup, nobody)]
    session.expire_all()
    loaded = (await session.scalars(select(Article).where(Article.id.in_(ids)))).unique().all()
    by_title = {a.title: a for a in loaded}
    waiting, dup, nobody = by_title["Waiting"], by_title["Copy"], by_title["Unrated story"]
    codes = {a.title: unscored_reason(a).code for a in (waiting, dup, nobody)}
    assert codes == {"Waiting": "waiting", "Copy": "duplicate", "Unrated story": "unrated"}
    assert unscored_reason(nobody).rate_outlet

    from curator.tests.conftest import rate_source

    numberless = await make_source(session, "No Number")
    rating = await rate_source(session, numberless, reliability=None)
    await session.refresh(numberless)
    assert rating.reliability_score is None
    article = await make_article(session, numberless, "Satire story")
    article_id = article.id
    session.expire_all()
    article = (await session.scalars(select(Article).where(Article.id == article_id))).unique().one()
    assert unscored_reason(article).code == "no_number"

    status = await scoring_status(session)
    assert (status.waiting, status.duplicates, status.unrated, status.no_number) == (2, 1, 1, 1)


async def test_score_now_works_on_a_duplicate_and_refuses_an_unrated_outlet(web, session, monkeypatch, settings):
    rated = await make_rated_source(session, "Rated")
    original = await make_article(session, rated, "Original")
    dup = await make_article(session, rated, "Copy", duplicate_of_id=original.id)
    unrated = await make_article(session, await make_source(session, "Nobody"), "Unrated")
    handler, _ = ollama_replying(GOOD)
    monkeypatch.setattr(web_module, "make_web_client", lambda: mock_client(handler))
    ids = (dup.id, unrated.id)

    ok = await web.post(f"/articles/{ids[0]}/score", headers=LOCAL, data={"next": "/"})
    assert "Scored" in ok.headers["location"]
    refused = await web.post(f"/articles/{ids[1]}/score", headers=LOCAL, data={"next": "/"})
    assert "no+outside+rating" in refused.headers["location"]
    await session.rollback()
    assert await session.scalar(select(func.count(ArticleScore.id))) == 1


async def test_the_articles_page_says_why_and_offers_score_now(web, session):
    source = await make_rated_source(session, "Rated")
    await make_article(session, source, "Waiting story")
    await make_article(session, await make_source(session, "Nobody"), "Unrated story")
    session.add(Topic(name="T", is_active=True))
    await session.commit()
    page = (await web.get("/?days=0")).text
    assert 'data-reason="waiting"' in page and 'data-reason="unrated"' in page
    assert "Score now" in page and "Rate this outlet" in page
    assert "waiting to be scored" in page
