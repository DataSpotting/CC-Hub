"""What the prune keeps, and for how long: copies, ordinary, For you, lasting, the tick."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from hub.curator import housekeeping, jobs
from hub.curator.housekeeping import prune
from hub.curator.models import Article, ArticleRating, ArticleScore, PublishedPost
from hub.curator.stories import also_reported_by
from tests.curator.conftest import NOW, make_article, make_source

DAYS = 10


async def _article(session, source, title, age_days, *, best=None, lasting=False, copy_of=None,
                   keep=False):
    article = await make_article(session, source, title, fetched_at=NOW - timedelta(days=age_days),
                                 duplicate_of_id=copy_of)
    article.for_you_best = best
    article.keep_from_prune = keep
    if lasting:
        session.add(ArticleScore(article_id=article.id, relevance=4, combined_score=70,
                                 shelf_life="lasting", scored_at=NOW))
    await session.commit()
    return article.id


async def _left(session, ids):
    found = set((await session.scalars(select(Article.id).where(Article.id.in_(ids)))).all())
    return {i for i in ids if i in found}


async def test_copies_go_after_three_days_and_their_outlet_is_remembered(session):
    kept_outlet = await make_source(session, "Kept Outlet")
    other = await make_source(session, "Other Outlet")
    story = await _article(session, kept_outlet, "The story", 1)
    young = await _article(session, other, "Young copy", 2, copy_of=story)
    old = await _article(session, other, "Old copy", 4, copy_of=story)

    result = await prune(session, DAYS, now=NOW)

    assert await _left(session, [story, young, old]) == {story, young}
    assert result.copies == 1
    noted = await session.scalar(select(Article.also_reported).where(Article.id == story))
    assert noted == ["Other Outlet"]
    assert (await also_reported_by(session, [story]))[story] == ["Other Outlet"]


async def test_ordinary_articles_go_after_the_prune_window(session):
    source = await make_source(session, "Ordinary")
    nine = await _article(session, source, "Nine days", 9)
    eleven = await _article(session, source, "Eleven days", 11)
    weak = await _article(session, source, "A weak match", 11, best=70.0)
    result = await prune(session, DAYS, now=NOW)
    assert await _left(session, [nine, eleven, weak]) == {nine}
    assert result.ordinary == 2


async def test_for_you_recommendations_stay_thirty_days(session):
    source = await make_source(session, "Recommended")
    young = await _article(session, source, "29 days", 29, best=80.0)
    old = await _article(session, source, "31 days", 31, best=80.0)
    edge = await _article(session, source, "Exactly the top quarter", 20, best=75.0)
    result = await prune(session, DAYS, now=NOW)
    assert await _left(session, [young, old, edge]) == {young, edge}
    assert result.for_you == 1


async def test_lasting_recommendations_stay_half_a_year(session):
    source = await make_source(session, "Lasting")
    young = await _article(session, source, "179 days", 179, best=90.0, lasting=True)
    old = await _article(session, source, "181 days", 181, best=90.0, lasting=True)
    not_for_me = await _article(session, source, "Lasting, not recommended", 11, lasting=True)
    result = await prune(session, DAYS, now=NOW)
    assert await _left(session, [young, old, not_for_me]) == {young}
    assert result.timeless == 1


async def test_past_the_cap_the_oldest_lasting_stories_go_first(session, monkeypatch):
    monkeypatch.setattr(housekeeping, "TIMELESS_CAP", 3)
    source = await make_source(session, "Capped")
    ages = [40, 60, 80, 100, 120]
    ids = [await _article(session, source, f"Lasting {age}", age, best=90.0, lasting=True)
           for age in ages]
    within = await _article(session, source, "Still inside 30 days", 10, best=90.0, lasting=True)
    result = await prune(session, DAYS, now=NOW)
    assert await _left(session, [*ids, within]) == {*ids[:3], within}
    assert result.over_cap == 2


async def test_the_tick_keeps_a_story_until_it_has_a_post(session):
    source = await make_source(session, "Ticked")
    ticked = await _article(session, source, "Ticked and old", 60, keep=True)
    posted = await _article(session, source, "Ticked, then drafted", 60, keep=True)
    session.add(PublishedPost(article_id=posted, idempotency_key="tick-post", status="draft"))
    await session.commit()

    result = await prune(session, DAYS, now=NOW)

    assert await _left(session, [ticked, posted]) == {ticked, posted}
    assert result.ticks_cleared == 1
    ticks = dict((await session.execute(
        select(Article.id, Article.keep_from_prune).where(Article.id.in_([ticked, posted]))
    )).all())
    assert ticks == {ticked: True, posted: False}, "the post keeps it now, so the tick has done its job"


async def test_rated_and_posted_stories_are_never_pruned(session):
    source = await make_source(session, "Forever")
    rated = await _article(session, source, "Rated long ago", 400)
    posted = await _article(session, source, "Posted long ago", 400)
    session.add(ArticleRating(article_id=rated, interest=4, factuality=3, created_at=NOW))
    session.add(PublishedPost(article_id=posted, idempotency_key="old-post", status="rejected"))
    await session.commit()
    await prune(session, DAYS, now=NOW)
    assert await _left(session, [rated, posted]) == {rated, posted}


async def test_a_dry_run_counts_each_kind_and_deletes_nothing(session):
    source = await make_source(session, "Dry")
    story = await _article(session, source, "Kept story", 1)
    ids = [
        await _article(session, source, "Copy", 5, copy_of=story),
        await _article(session, source, "Ordinary", 12),
        await _article(session, source, "For you", 40, best=80.0),
    ]
    result = await prune(session, DAYS, now=NOW, dry_run=True)
    assert (result.articles, result.copies, result.ordinary, result.for_you) == (3, 1, 1, 1)
    assert await _left(session, ids) == set(ids)


@pytest.mark.parametrize("since, runs", [(None, True), (timedelta(hours=2), False), (timedelta(hours=25), True)])
async def test_a_cycle_prunes_only_when_a_day_has_passed(session, settings, since, runs):
    if since is not None:
        await jobs.run_prune(settings, now=NOW - since)  # the last prune, by any route
    source = await make_source(session, "Cycle")
    old = await _article(session, source, "Old enough to go", 30)

    result = await jobs.prune_if_due(settings, now=NOW)

    assert (result is not None) is runs
    assert (await _left(session, [old]) == set()) is runs


async def test_an_older_database_gets_the_copy_link_index(db, tmp_path):
    # Without it every pruned article scanned the table for its copies (foreign
    # keys on, ON DELETE SET NULL): the first big prune took a minute.
    import sqlite3

    from hub.curator import database

    path = tmp_path / "test.db"
    with sqlite3.connect(path) as con:
        con.execute("DROP INDEX ix_articles_duplicate_of_id")
    await database.init_db()
    with sqlite3.connect(path) as con:
        names = {row[1] for row in con.execute("PRAGMA index_list(articles)")}
    assert "ix_articles_duplicate_of_id" in names
