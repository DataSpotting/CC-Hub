"""One story from several outlets: folding the copies into the best-rated one."""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from hub.curator import stories
from hub.curator.models import Article, ArticleRating, ArticleScore, PublishedPost
from hub.curator.scoring import OllamaClient, score_pending
from tests.curator.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    mock_client,
)
from tests.curator.test_scoring import GOOD

#: Headlines as the fake embedding model sees them: the Fed story three ways,
#: close to one another; everything else points somewhere of its own.
FED = {
    "Fed holds rates steady": [1.0, 0.1, 0.0, 0.0],
    "Federal Reserve keeps interest rates unchanged": [1.0, 0.0, 0.1, 0.0],
    "Fed leaves rates alone again": [1.0, 0.05, 0.05, 0.0],
}


WIDTH = 64


def ollama(vectors=None, *, embed=True, chat=GOOD, asked=None):
    """A fake Ollama: ``/api/embed`` from ``vectors`` (or not pulled), chat from ``chat``."""
    vectors = {**FED, **(vectors or {})}
    own: dict[str, int] = {}

    def handler(request):
        body = json.loads(request.content)
        if request.url.path == "/api/embed":
            if not embed:
                return httpx.Response(404, json={"error": "model not found"})
            if asked is not None:
                asked.extend(body["input"])
            out = []
            for title in body["input"]:
                if title in vectors:
                    vector = vectors[title] + [0.0] * (WIDTH - len(vectors[title]))
                else:  # a direction of its own: unlike anything else
                    own.setdefault(title, 4 + len(own))
                    vector = [0.0] * WIDTH
                    vector[own[title]] = 1.0
                out.append(vector)
            return httpx.Response(200, json={"embeddings": out})
        return httpx.Response(200, json={"message": {"content": json.dumps(chat)}})

    return handler


async def _fed_story(session):
    low = await make_rated_source(session, "Low Wire", reliability=0.5)
    reuters = await make_rated_source(session, "Reuters", reliability=0.95)
    blog = await make_source(session, "Some Blog", source_type="publisher", config={})
    first = await make_article(session, low, "Fed holds rates steady", fetched_at=NOW - timedelta(hours=5))
    best = await make_article(session, reuters, "Federal Reserve keeps interest rates unchanged",
                              fetched_at=NOW - timedelta(hours=3))
    unrated = await make_article(session, blog, "Fed leaves rates alone again", fetched_at=NOW - timedelta(hours=1))
    return first, best, unrated


async def _dup_of(session, article_id):
    return await session.scalar(select(Article.duplicate_of_id).where(Article.id == article_id))


async def fold(session, settings, handler, **kwargs):
    async with mock_client(handler) as client:
        return await stories.fold_same_stories(session, client, settings, now=NOW, **kwargs)


async def test_reworded_headlines_fold_into_the_best_rated_outlet(session, settings):
    first, best, unrated = await _fed_story(session)
    other = await make_article(session, await make_rated_source(session, "KXAN", reliability=0.8),
                               "Wildfire spreads near Austin")
    report = await fold(session, settings, ollama())

    assert (report.method, report.groups, report.folded) == ("embedding", 1, 2)
    assert await _dup_of(session, best.id) is None, "Reuters is the best-rated outlet"
    assert await _dup_of(session, first.id) == best.id
    assert await _dup_of(session, unrated.id) == best.id, "an unrated outlet's copy folds under a rated one"
    assert await _dup_of(session, other.id) is None


async def test_a_story_you_rated_or_posted_is_never_folded(session, settings):
    first, best, unrated = await _fed_story(session)
    session.add(ArticleRating(article_id=first.id, interest=4, factuality=4, created_at=NOW))
    session.add(PublishedPost(article_id=unrated.id, idempotency_key=uuid.uuid4().hex, status="draft", text="x"))
    await session.commit()
    await fold(session, settings, ollama())

    assert await _dup_of(session, first.id) is None and await _dup_of(session, unrated.id) is None
    assert await _dup_of(session, best.id) in (first.id, unrated.id), "the unprotected copy joins yours"


async def test_different_stories_that_share_a_name_are_not_folded(session, settings):
    source = await make_rated_source(session, "Wire", reliability=0.9)
    one = await make_article(session, source, "Trump signs tariff order on steel")
    two = await make_article(session, source, "Trump visits flooded Texas town")
    report = await fold(session, settings, ollama())
    assert report.folded == 0
    assert await _dup_of(session, one.id) is None and await _dup_of(session, two.id) is None


async def test_without_the_embedding_model_only_near_identical_headlines_fold(session, settings):
    source = await make_rated_source(session, "Texas Tribune", reliability=0.9)
    other = await make_rated_source(session, "Houston Wire", reliability=0.7)
    kept = await make_article(session, source, "Texas House passes school voucher bill")
    copy = await make_article(session, other, "Texas House passes school voucher bill again")
    different = await make_article(session, other, "Texas House passes school funding bill")
    report = await fold(session, settings, ollama(embed=False))

    assert report.method == "words" and "ollama pull" in report.note
    assert await _dup_of(session, copy.id) == kept.id
    assert await _dup_of(session, different.id) is None, "five of seven words is not the same story"


async def test_a_dry_run_shows_the_groups_and_writes_nothing(session, settings):
    first, _best, _unrated = await _fed_story(session)
    report = await fold(session, settings, ollama(), dry_run=True)

    assert report.folded == 2
    (group,) = report.sample
    assert group.kept.outlet == "Reuters" and {c.outlet for c in group.folded} == {"Low Wire", "Some Blog"}
    assert all(0.85 <= c.similarity <= 1.0 for c in group.folded)
    assert await _dup_of(session, first.id) is None
    stored = await session.scalar(select(func.count()).where(Article.title_embedding.is_not(None)))
    assert stored == 0


async def test_each_headline_is_embedded_once(session, settings):
    await _fed_story(session)
    asked: list[str] = []
    await fold(session, settings, ollama(asked=asked))
    assert len(asked) == 3
    await make_article(session, await make_rated_source(session, "AP", reliability=0.9), "Fed holds rates again")
    asked.clear()
    await fold(session, settings, ollama(asked=asked))
    assert asked == ["Fed holds rates again"]


async def test_exact_duplicates_follow_their_story(session, settings):
    first, best, _unrated = await _fed_story(session)
    mirror = await make_rated_source(session, "Mirror", reliability=0.5)
    echo = await make_article(session, mirror, "Fed holds rates steady!", duplicate_of_id=first.id)
    await fold(session, settings, ollama())
    assert await _dup_of(session, echo.id) == best.id, "chains stay one deep"


async def test_scoring_folds_first_and_scores_each_story_once(session, settings):
    _first, best, _unrated = await _fed_story(session)
    async with mock_client(ollama()) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)
    assert report.folded == 2
    scores = (await session.scalars(select(ArticleScore))).all()
    assert [s.article_id for s in scores] == [best.id], "only the kept copy cost Ollama a score"


async def test_a_folding_failure_never_stops_scoring(session, settings, monkeypatch):
    await _fed_story(session)

    async def broken(*args, **kwargs):
        raise RuntimeError("embedding exploded")

    monkeypatch.setattr(stories, "fold_same_stories", broken)
    async with mock_client(ollama()) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)
    assert report.scored == 2, "the two rated copies are scored the old way"
    assert "embedding exploded" in report.folded_note


async def test_the_page_lists_the_other_outlets_and_their_copies(web, session, settings):
    _first, best, _unrated = await _fed_story(session)
    await fold(session, settings, ollama())

    page = (await web.get("/?days=0")).text
    assert "also reported by Low Wire, Some Blog" in page
    assert "Fed holds rates steady" not in page, "the copies are folded away"
    copies = (await web.get(f"/?copies={best.id}")).text
    assert "Fed holds rates steady" in copies and "Federal Reserve keeps interest rates unchanged" in copies


async def test_the_stories_command_previews_the_groups(session, settings, monkeypatch, capsys):
    from hub.curator import cli

    await _fed_story(session)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(ollama())))
    monkeypatch.setattr(stories, "utcnow", lambda: NOW)
    await cli._stories(argparse.Namespace(days=3, dry_run=True), settings)
    out = capsys.readouterr().out
    assert "keep  Federal Reserve keeps interest rates unchanged  (Reuters)" in out
    assert "Would fold 2 articles into 1 stories from the last 3 days" in out
