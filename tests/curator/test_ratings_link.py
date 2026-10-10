"""Rated sources: linking, bridges, hand-entered ratings, and what scoring does with them."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from curator.models import ArticleScore, OutletRating, Source, SourceBridge, Topic
from curator.ratings.link import (
    RatingRejected,
    bridge,
    link_all,
    link_source,
    link_unlinked,
    set_manual_rating,
    unbridge,
)
from curator.ratings.mbfc import parse_mbfc
from curator.ratings.normalise import name_key
from curator.ratings.store import upsert_rows
from curator.scoring import (
    OllamaClient,
    build_messages,
    combined_score,
    describe_rating,
    score_pending,
    unscored_articles,
)
from curator.tests.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    mock_client,
)
from curator.tests.test_ratings import record
from curator.tests.test_scoring import GOOD, ollama_replying


async def store(session, *records):
    await upsert_rows(session, parse_mbfc(list(records)).rows, now=NOW)


def assoc(**kw) -> dict:
    return record(**kw)


# --- The score ---------------------------------------------------------------


def test_the_rating_is_all_forty_trust_points():
    assert combined_score(1, 0, 1.0) == 40
    assert combined_score(1, 0, 0.5) == 20
    assert combined_score(1, 0, 0.0) == 0
    assert combined_score(5, 1, 1.0) == 100


def test_a_more_reliable_outlet_scores_higher_everything_else_equal():
    scores = [combined_score(4, 0.5, r) for r in (0.0, 0.25, 0.5, 0.75, 1.0)]
    assert scores == sorted(scores) and len(set(scores)) == 5


def test_a_reliability_out_of_range_is_clamped():
    assert combined_score(3, 0, 7) == combined_score(3, 0, 1)
    assert combined_score(3, 0, -2) == combined_score(3, 0, 0)


# --- The prompt --------------------------------------------------------------


async def test_the_prompt_describes_the_rating_in_words_and_uses_the_number_over_the_label(session):
    source = await make_source(session, "Beijing Review")
    article = await make_article(session, source, "A story")
    await store(session, record(Source="Beijing Review", **{
        "Factual Reporting": "High", "Factual Score": 6.1, "Credibility": "Low",
        "Political Bias": "Left-Center"}))
    rating = await session.scalar(select(OutletRating))
    text = describe_rating(rating)
    assert text == "factual reporting Mixed; credibility Low; political lean Left-Center"
    assert "6.1" not in text
    user = build_messages(article, [], [], rating)[1]["content"]
    assert "rated by Media Bias/Fact Check: factual reporting Mixed" in user
    assert "reader-assigned" not in user


async def test_an_unrated_source_keeps_the_old_prompt_line(session):
    source = await make_source(session, "Hand Set", credibility=0.7)
    article = await make_article(session, source, "A story")
    user = build_messages(article, [], [])[1]["content"]
    assert "reader-assigned credibility 0.70" in user


# --- Which articles get scored -----------------------------------------------


async def test_articles_from_unrated_outlets_are_not_picked(session):
    rated = await make_rated_source(session, "Rated")
    unrated = await make_source(session, "Unrated")
    a = await make_article(session, rated, "Fed holds rates")
    await make_article(session, unrated, "Fed holds rates again")
    batch = await unscored_articles(session, 10, [])
    assert [x.id for x in batch] == [a.id]


async def test_a_rating_with_no_reliability_does_not_count_as_rated(session):
    satire = await make_source(session, "Satire Site")
    await store(session, record(Source="Satire Site", **{
        "Source ID#": 9, "Factual Reporting": "N/A", "Factual Score": None}))
    await link_source(session, satire)
    await session.commit()
    await make_article(session, satire, "Onion-ish headline")
    assert await unscored_articles(session, 10, []) == []


async def test_scoring_links_a_new_outlet_on_its_own_and_skips_the_unrated(session, settings):
    await store(session, record(Source="Example Gazette", **{
        "Source URL": "examplegazette.com", "Factual Reporting": "High", "Factual Score": 1.0}))
    gazette = await make_source(session, "Example Gazette", source_type="publisher", config={})
    stranger = await make_source(session, "Stranger Daily", source_type="publisher", config={})
    session.add(Topic(name="Fed", category="Economy", is_active=True))
    await session.commit()
    good = await make_article(session, gazette, "Fed holds rates")
    skipped = await make_article(session, stranger, "Fed holds rates, says Stranger")
    handler, _ = ollama_replying({**GOOD, "topic": "Fed"})

    async with mock_client(handler) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)

    assert report.scored == 1
    scores = (await session.scalars(select(ArticleScore))).all()
    assert [s.article_id for s in scores] == [good.id]
    assert scores[0].source_reliability == pytest.approx(0.9)
    assert scores[0].combined_score == combined_score(5, 0.0, 0.9)
    assert skipped.id not in {s.article_id for s in scores}


async def test_the_prompt_the_model_sees_carries_the_outlets_rating(session, settings):
    await store(session, record(Source="Example Gazette", **{"Source URL": "examplegazette.com"}))
    gazette = await make_source(session, "Example Gazette", source_type="publisher", config={})
    await make_article(session, gazette, "Fed holds rates")
    handler, requests = ollama_replying(GOOD)
    async with mock_client(handler) as client:
        await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)
    sent = requests[0]["messages"][1]["content"]
    assert ("rated by Media Bias/Fact Check: factual reporting High; credibility High; "
            "political lean Left-Center") in sent


# --- Linking -----------------------------------------------------------------


async def test_link_unlinked_only_touches_sources_with_articles_waiting(session):
    await store(session, record(Source="Waiting Post", **{"Source URL": "waiting.example"}),
                record(Source="Idle Post", **{"Source ID#": 2, "Source URL": "idle.example"}))
    waiting = await make_source(session, "Waiting Post", source_type="publisher", config={})
    idle = await make_source(session, "Idle Post", source_type="publisher", config={})
    await make_article(session, waiting, "A story")
    result = await link_unlinked(session)
    await session.refresh(waiting)
    await session.refresh(idle)
    assert (result.linked, result.unrated) == (1, 0)
    assert waiting.outlet_rating_id is not None and idle.outlet_rating_id is None


async def test_link_all_picks_up_a_newly_imported_rating(session):
    source = await make_source(session, "Late Arrival", source_type="publisher", config={})
    assert (await link_all(session)).unrated == 1
    await store(session, record(Source="Late Arrival"))
    result = await link_all(session)
    await session.refresh(source)
    assert result.linked == 1 and source.outlet_rating_id is not None


# --- Bridges -----------------------------------------------------------------


async def _two_outlets(session):
    await store(
        session,
        record(Source="Associated Press", **{"Source ID#": 1, "Source URL": "apnews.com"}),
        record(Source="Other Outlet", **{"Source ID#": 2, "Source URL": "other.example"}),
    )
    return {r.outlet_name: r for r in (await session.scalars(select(OutletRating))).all()}


async def test_a_bridge_ties_a_source_to_an_outlet_and_future_articles_use_it(session):
    outlets = await _two_outlets(session)
    source = await make_source(session, "AP Wire Thing", source_type="publisher", config={})
    await bridge(session, source, outlets["Associated Press"])
    await session.commit()
    assert source.outlet_rating_id == outlets["Associated Press"].id
    assert (await session.scalar(select(SourceBridge))).name_key == name_key("AP Wire Thing")
    # A later article, and a later full relink, both keep it.
    await make_article(session, source, "Later story")
    await link_all(session)
    await session.refresh(source)
    assert source.outlet_rating_id == outlets["Associated Press"].id
    assert len(await unscored_articles(session, 10, [])) == 1


async def test_a_bridge_beats_an_automatic_match(session):
    outlets = await _two_outlets(session)
    source = await make_source(session, "Other Outlet", source_type="publisher", config={})
    await link_source(session, source)
    assert source.outlet_rating_id == outlets["Other Outlet"].id
    await bridge(session, source, outlets["Associated Press"])
    await link_all(session)
    await session.refresh(source)
    assert source.outlet_rating_id == outlets["Associated Press"].id


async def test_a_bridge_covers_a_source_recreated_under_the_same_name(session):
    outlets = await _two_outlets(session)
    first = await make_source(session, "AP Wire Thing", source_type="publisher", config={})
    await bridge(session, first, outlets["Associated Press"])
    await session.commit()
    await session.delete(first)
    await session.commit()
    again = await make_source(session, "AP Wire Thing.", source_type="publisher", config={})
    await link_source(session, again)
    assert again.outlet_rating_id == outlets["Associated Press"].id


async def test_two_sources_whose_names_normalise_alike_share_a_bridge(session):
    outlets = await _two_outlets(session)
    a = await make_source(session, "The AP Thing", source_type="publisher", config={})
    b = await make_source(session, "AP Thing", source_type="publisher", config={})
    await bridge(session, a, outlets["Associated Press"])
    await session.commit()
    await session.refresh(b)
    assert b.outlet_rating_id == outlets["Associated Press"].id


async def test_unbridging_returns_the_source_to_the_automatic_rules(session):
    outlets = await _two_outlets(session)
    source = await make_source(session, "Other Outlet", source_type="publisher", config={})
    await bridge(session, source, outlets["Associated Press"])
    await unbridge(session, source)
    await session.commit()
    assert source.outlet_rating_id == outlets["Other Outlet"].id
    assert await session.scalar(select(SourceBridge)) is None


async def test_a_bridge_survives_a_reimport_of_the_ratings(session):
    outlets = await _two_outlets(session)
    source = await make_source(session, "AP Wire Thing", source_type="publisher", config={})
    await bridge(session, source, outlets["Associated Press"])
    await session.commit()
    await store(session, record(Source="Associated Press", **{
        "Source ID#": 1, "Source URL": "apnews.com", "Factual Score": 0.2}))
    await link_all(session)
    await session.refresh(source)
    assert source.outlet_rating_id == outlets["Associated Press"].id


# --- Hand-entered ratings ----------------------------------------------------


async def test_a_manual_rating_makes_an_unrated_outlet_scoreable(session):
    source = await make_source(session, "Federal Reserve press releases",
                               source_type="rss", config={"url": "https://fed.example/feed"})
    await make_article(session, source, "Rates announced")
    assert await unscored_articles(session, 10, []) == []
    rating = await set_manual_rating(session, source, reliability="Very High", number=None,
                                     lean="Least Biased", now=NOW)
    await session.commit()
    assert (rating.provider, rating.reliability, rating.reliability_score) == ("manual", "Very High", 1.0)
    assert rating.lean_score == 0.0
    assert len(await unscored_articles(session, 10, [])) == 1


async def test_a_manual_number_alone_picks_the_label_and_scores_from_the_number(session):
    source = await make_source(session, "Hand Rated", source_type="publisher", config={})
    rating = await set_manual_rating(session, source, reliability="", number="6.1",
                                     lean=None, now=NOW)
    assert rating.reliability == "Mixed" and rating.raw_score == 6.1
    assert rating.reliability_score == pytest.approx(0.39)
    assert rating.lean is None and rating.lean_score is None


async def test_rating_by_hand_again_updates_the_same_rating(session):
    source = await make_source(session, "Hand Rated", source_type="publisher", config={})
    await set_manual_rating(session, source, reliability="Mixed", number=None, lean=None, now=NOW)
    await set_manual_rating(session, source, reliability="High", number=None, lean="Left", now=NOW)
    await session.commit()
    rows = (await session.scalars(select(OutletRating).where(OutletRating.provider == "manual"))).all()
    assert len(rows) == 1 and rows[0].reliability == "High" and rows[0].lean == "Left"


@pytest.mark.parametrize("kwargs, message", [
    ({"reliability": "", "number": None, "lean": "Left"}, "Give a factual"),
    ({"reliability": "Excellent", "number": None, "lean": None}, "Factual reporting must be"),
    ({"reliability": "High", "number": "11", "lean": None}, "between 0 and 10"),
    ({"reliability": "High", "number": "abc", "lean": None}, "between 0 and 10"),
    ({"reliability": "High", "number": "nan", "lean": None}, "between 0 and 10"),
    ({"reliability": "High", "number": None, "lean": "Sideways"}, "Political lean must be"),
])
async def test_a_bad_manual_rating_is_refused_and_stores_nothing(session, kwargs, message):
    source = await make_source(session, "Hand Rated", source_type="publisher", config={})
    with pytest.raises(RatingRejected, match=message):
        await set_manual_rating(session, source, now=NOW, **kwargs)
    assert await session.scalar(select(OutletRating)) is None


async def test_a_manual_rating_does_not_touch_another_providers_rows(session):
    await store(session, record(Source="Same Name"))
    source = await make_source(session, "Same Name", source_type="publisher", config={})
    await set_manual_rating(session, source, reliability="Low", number=None, lean=None, now=NOW)
    await session.commit()
    mbfc = await session.scalar(select(OutletRating).where(OutletRating.provider == "mbfc"))
    assert mbfc.reliability == "High"
    assert (await session.get(Source, source.id)).rating.provider == "manual"


async def test_the_models_own_factuality_answer_does_not_change_the_score(session, settings):
    source = await make_rated_source(session, "Steady Post", reliability=0.8)
    await make_article(session, source, "Plain story about weather")
    await make_article(session, source, "Plain story about traffic")
    for factuality in (5, 1):
        reply = {"relevance": 4, "factuality": factuality, "topic": "none", "reasoning": "x"}
        handler, _ = ollama_replying(reply)
        async with mock_client(handler) as client:
            await score_pending(session, OllamaClient(client, settings), limit=1, now=NOW)
    scores = (await session.scalars(select(ArticleScore))).all()
    assert sorted(s.factuality for s in scores) == [1, 5]  # still recorded...
    assert {s.combined_score for s in scores} == {combined_score(4, 0.0, 0.8)}  # ...not counted
