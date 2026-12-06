"""Draining the scoring queue, recording why an article was not scored, scoring one by hand."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from hub.curator import web as web_module
from hub.curator.models import Article, ArticleScore, Topic
from hub.curator.scoring import (
    OllamaClient,
    pick_batch,
    score_pending,
    scoring_status,
    unscored_reason,
)
from tests.curator.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    mock_client,
    no_embedding,
)
from tests.curator.test_scoring import GOOD, ollama_replying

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
    async with mock_client(no_embedding(handler)) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=4,
                                     drain=True, now=NOW)
    assert report.scored == 10 and len(requests) == 10
    assert await session.scalar(select(func.count(ArticleScore.id))) == 10
    assert (await scoring_status(session)).waiting == 0


async def test_without_drain_it_is_still_one_batch(session, settings):
    source = await make_rated_source(session)
    await _many(session, source, 7)
    handler, requests = ollama_replying(GOOD)
    async with mock_client(no_embedding(handler)) as client:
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

    async with mock_client(no_embedding(handler)) as client:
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

    async with mock_client(no_embedding(handler)) as client:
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

    async with mock_client(no_embedding(handler)) as client:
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

    from tests.curator.conftest import rate_source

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


# --- Comparing models --------------------------------------------------------


def _by_model(answers: dict, missing=(), events=None):
    """A fake Ollama whose relevance depends on the model asked. ``events``, if
    given, records each chat and unload in order."""
    seen = []
    loaded: list[str] = []

    def handler(request):
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": n} for n in loaded]})
        body = json.loads(request.content)
        if request.url.path == "/api/generate":
            loaded[:] = [n for n in loaded if n != body["model"]]
            if events is not None:
                events.append(("unload", body["model"]))
            return httpx.Response(200, json={"done": True})
        if body["model"] not in loaded:
            loaded.append(body["model"])
        if events is not None:
            events.append(("chat", body["model"]))
        seen.append(body["model"])
        if body["model"] in missing:
            return httpx.Response(404, json={"error": "not found"})
        reply = dict(GOOD, relevance=answers[body["model"]])
        return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})

    return handler, seen


async def _scored(session, n, *, rate=()):
    from hub.curator.articles import rate_article

    source = await make_rated_source(session)
    made = []
    for i in range(n):
        article = await make_article(session, source, f"Compared {i}", fetched_at=NOW - timedelta(minutes=i))
        session.add(ArticleScore(article_id=article.id, relevance=3, combined_score=50.0,
                                 model_version="old", scored_at=NOW))
        made.append(article.id)
    await session.commit()
    for index, interest in rate:
        await rate_article(session, made[index], interest, 3, None, now=NOW)
    return made


async def test_each_model_is_tried_on_the_same_articles_and_nothing_is_written(session, settings):
    from hub.curator.scoring import compare_models

    await _scored(session, 5)
    handler, seen = _by_model({"big": 5, "small": 2})
    async with mock_client(no_embedding(handler)) as client:
        result = await compare_models(session, client, settings, ["big", "small"], limit=4, now=NOW)
    assert len(result.articles) == 4
    big, small = result.trials
    assert [a[0] for a in big.answers] == [5] * 4 and [a[0] for a in small.answers] == [2] * 4
    assert seen == ["big"] * 4 + ["small"] * 4
    # Nothing changed: still the old scores, no failure marks.
    session.expire_all()
    scores = (await session.scalars(select(ArticleScore))).all()
    assert {s.model_version for s in scores} == {"old"} and {s.combined_score for s in scores} == {50.0}
    assert await session.scalar(select(func.count(Article.id)).where(Article.score_error_kind.is_not(None))) == 0


async def test_each_compared_model_starts_on_an_empty_gpu(session, settings):
    from hub.curator.scoring import compare_models

    await _scored(session, 2)
    events: list = []
    handler, _ = _by_model({"big": 5, "small": 2}, events=events)
    async with mock_client(no_embedding(handler)) as client:
        await compare_models(session, client, settings, ["big", "small"], limit=2, now=NOW)
    assert events == [
        ("chat", "big"), ("chat", "big"),
        ("unload", "big"), ("chat", "small"), ("chat", "small"),
        ("unload", "small"),
    ], "the last model is unloaded before the next starts, and after the run"


async def test_a_model_that_is_not_pulled_is_skipped_with_its_pull_command(session, settings):
    from hub.curator.scoring import compare_models

    await _scored(session, 3)
    handler, _ = _by_model({"ok": 4, "gone": 4}, missing={"gone"})
    async with mock_client(no_embedding(handler)) as client:
        result = await compare_models(session, client, settings, ["gone", "ok"], limit=3, now=NOW)
    gone, ok = result.trials
    assert "ollama pull gone" in gone.skipped and gone.answers == []
    assert len(ok.answers) == 3 and ok.skipped is None


async def test_articles_you_rated_are_sampled_first(session, settings):
    from hub.curator.scoring import comparison_sample

    made = await _scored(session, 6, rate=[(5, 5), (4, 1)])  # the two oldest, rated
    sample = await comparison_sample(session, 3)
    assert {made[5], made[4]} <= {a.id for a in sample} and len(sample) == 3


async def test_the_compare_command_prints_a_table_and_how_each_model_tracks_your_ratings(
    session, settings, monkeypatch, capsys
):
    import argparse

    from hub.curator import cli

    await _scored(session, 6, rate=[(0, 5), (1, 1), (2, 3), (3, 4)])
    handler, _ = _by_model({"tracks": 5, "flat": 3})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    code = await cli._compare(session, argparse.Namespace(models="tracks,flat", limit=6), settings)
    out = capsys.readouterr().out
    assert code == 0 and "Nothing is written" in out and "Compared 0" in out
    assert "tracks: 6 scored" in out and "flat: 6 scored" in out
    assert "average gap from the existing score" in out
    # A model that always answers the same cannot track ratings that vary.
    assert "do not vary" in out or "correlation" in out
    no_models = await cli._compare(session, argparse.Namespace(models="", limit=6), settings)
    assert no_models == 1


# --- A separate drafting model -------------------------------------------------


def test_drafts_use_draft_model_and_everything_else_keeps_the_scoring_model(settings):
    from hub.curator.drafting import draft_client

    plain = draft_client(None, settings)
    assert plain.model == settings.ollama_model  # blank DRAFT_MODEL: unchanged

    split = settings.model_copy(update={"ollama_model": "fast", "draft_model": "  big  "})
    assert draft_client(None, split).model == "big"
    assert split.ollama_model == "fast"  # the settings are copied, never changed


async def test_the_draft_stage_and_buttons_ask_the_draft_model(session, settings, web, monkeypatch, ollama_on):
    import json as _json

    from hub.curator import web as web_module
    from tests.curator.conftest import make_rated_source

    split = settings.model_copy(update={"ollama_model": "fast", "draft_model": "big",
                                        "suggest_threshold": 0.0})
    asked = []

    def handler(request):
        body = _json.loads(request.content)
        asked.append(body["model"])
        if "headline" in _json.dumps(body.get("format", {})):
            return httpx.Response(200, json={"message": {"content": _json.dumps(
                {"headline": "h", "text": "Rates held, according to Reuters."})}})
        return httpx.Response(200, json={"message": {"content": _json.dumps(GOOD)}})

    source = await make_rated_source(session, "Wire")
    source.attribution = "Reuters"
    article = await make_article(session, source, "Rates held")
    article_id = article.id
    monkeypatch.setattr(web_module, "get_settings", lambda: split)
    monkeypatch.setattr(web_module, "make_droplet", lambda: None)

    async def no_rules(db):
        return {}
    monkeypatch.setattr(web_module, "_rules", no_rules)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    await web.post(f"/articles/{article_id}/draft", headers=LOCAL, data={"kind": "article"})
    assert "big" in asked and "fast" not in asked

    asked.clear()
    async with mock_client(no_embedding(handler)) as client:
        await score_pending(session, OllamaClient(client, split), limit=5, now=NOW)
    assert asked and set(asked) == {"fast"}
