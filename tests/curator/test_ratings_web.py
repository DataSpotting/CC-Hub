"""The Ratings page, its forms, and the article list's MBFC filter and badges."""

from __future__ import annotations

from sqlalchemy import select

from hub.curator.models import OutletRating, Source, SourceBridge
from hub.curator.ratings.link import link_source
from hub.curator.ratings.mbfc import parse_mbfc
from hub.curator.ratings.store import upsert_rows
from tests.curator.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    rate_source,
)
from tests.curator.test_ratings import record

ANY_TIME = "days=0"


async def store(session, *records):
    await upsert_rows(session, parse_mbfc(list(records)).rows, now=NOW)


async def test_the_page_lists_unrated_sources_busiest_first(web, session):
    quiet = await make_source(session, "Quiet Gazette", source_type="publisher", config={})
    busy = await make_source(session, "Busy Gazette", source_type="publisher", config={})
    await make_rated_source(session, "Rated Post", source_type="publisher", config={})
    await make_article(session, quiet, "one")
    for i in range(3):
        await make_article(session, busy, f"busy {i}")
    page = await web.get("/ratings")
    assert page.status_code == 200
    assert page.text.index("Busy Gazette") < page.text.index("Quiet Gazette")
    assert "Rated Post" not in page.text.split("Linked by you")[0].split("Unrated source")[1]


async def test_the_page_filters_unrated_sources_by_name(web, session):
    for name in ("Alpha Daily", "Beta Weekly"):
        source = await make_source(session, name, source_type="publisher", config={})
        await make_article(session, source, f"{name} story")
    page = await web.get("/ratings?q=alpha")
    assert "Alpha Daily" in page.text and "Beta Weekly" not in page.text


async def test_finding_an_outlet_lists_matches_with_a_link_button(web, session):
    await store(session, record(Source="Associated Press", **{"Source URL": "apnews.com"}))
    source = await make_source(session, "AP News", source_type="publisher", config={})
    await make_article(session, source, "a story")
    page = await web.get(f"/ratings?for={source.id}&find=associated")
    assert "Associated Press" in page.text and "This is it" in page.text
    page = await web.get(f"/ratings?for={source.id}&find=apnews.com")
    assert "Associated Press" in page.text
    page = await web.get(f"/ratings?for={source.id}&find=zzzzz")
    assert "No stored outlet matches" in page.text


async def test_linking_a_source_bridges_it_and_its_articles_become_rated(web, session):
    await store(session, record(Source="Associated Press", **{"Source URL": "apnews.com"}))
    outlet = await session.scalar(select(OutletRating))
    source = await make_source(session, "AP News", source_type="publisher", config={})
    await make_article(session, source, "a story")
    source_id, outlet_id = source.id, outlet.id

    response = await web.post(f"/ratings/{source_id}/link", data={"rating_id": outlet_id})
    assert response.status_code == 303 and response.headers["location"].startswith("/ratings")

    session.expire_all()
    assert (await session.get(Source, source_id)).outlet_rating_id == outlet_id
    assert await session.scalar(select(SourceBridge)) is not None
    page = await web.get("/ratings")
    assert "Linked by you" in page.text and "Associated Press" in page.text.split("Linked by you")[1]


async def test_unlinking_removes_the_bridge(web, session):
    await store(session, record(Source="Associated Press", **{"Source URL": "apnews.com"}))
    outlet = await session.scalar(select(OutletRating))
    # Not "AP News": the shipped alias list would link that one again.
    source = await make_source(session, "AP Wire Thing", source_type="publisher", config={})
    source_id, outlet_id = source.id, outlet.id
    await web.post(f"/ratings/{source_id}/link", data={"rating_id": outlet_id})
    response = await web.post(f"/ratings/{source_id}/unlink", data={})
    assert response.status_code == 303
    session.expire_all()
    assert (await session.get(Source, source_id)).outlet_rating_id is None
    assert await session.scalar(select(SourceBridge)) is None


async def test_rating_by_hand_stores_a_manual_rating(web, session):
    source = await make_source(session, "Federal Reserve press releases", source_type="rss",
                               config={"url": "https://fed.example/feed"})
    source_id = source.id
    response = await web.post(f"/ratings/{source_id}/manual", data={
        "reliability": "Very High", "number": "", "lean": "Least Biased"})
    assert response.status_code == 303 and "msg=" in response.headers["location"]
    session.expire_all()
    rating = await session.scalar(select(OutletRating).where(OutletRating.provider == "manual"))
    assert (rating.reliability, rating.lean) == ("Very High", "Least Biased")
    assert (await session.get(Source, source_id)).outlet_rating_id == rating.id


async def test_a_bad_hand_rating_comes_back_as_a_message_and_stores_nothing(web, session):
    source = await make_source(session, "Hand Rated", source_type="publisher", config={})
    response = await web.post(f"/ratings/{source.id}/manual", data={
        "reliability": "", "number": "", "lean": "Left"})
    assert response.status_code == 303 and "error=" in response.headers["location"]
    page = await web.get(response.headers["location"])
    assert "Give a factual-reporting rating" in page.text
    assert await session.scalar(select(OutletRating)) is None


async def test_a_missing_source_or_outlet_is_a_message_not_an_error(web):
    for path, data in (("/ratings/999/link", {"rating_id": 1}),
                       ("/ratings/999/manual", {"reliability": "High"}),
                       ("/ratings/999/unlink", {})):
        response = await web.post(path, data=data)
        assert response.status_code == 303 and "error=" in response.headers["location"]


async def test_a_redirect_target_off_the_site_is_ignored(web, session):
    source = await make_source(session, "Hand Rated", source_type="publisher", config={})
    response = await web.post(f"/ratings/{source.id}/manual", data={
        "reliability": "", "next": "https://evil.example/x"})
    assert response.headers["location"].startswith("/ratings")


async def test_a_hostile_source_name_is_escaped(web, session):
    source = await make_source(session, '<script>alert("x")</script>', source_type="publisher",
                               config={})
    await make_article(session, source, "story")
    page = await web.get("/ratings")
    assert "<script>alert" not in page.text and "&lt;script&gt;" in page.text


# --- The article list --------------------------------------------------------


async def test_articles_show_the_outlets_rating_or_say_unrated(web, session):
    rated = await make_source(session, "Reliable Post", source_type="publisher", config={})
    await rate_source(session, rated, reliability=0.9, label="High", lean_label="Left-Center")
    unrated = await make_source(session, "Mystery Post", source_type="publisher", config={})
    await make_article(session, rated, "Rated story")
    await make_article(session, unrated, "Unrated story")
    page = await web.get(f"/?{ANY_TIME}")
    assert "MBFC High · Left-Center" in page.text
    assert 'class="band band-none"' in page.text and "/ratings?q=Mystery%20Post" in page.text


async def test_the_factual_filter_picks_a_band_or_unrated(web, session):
    levels = {"Very High": 1.0, "High": 0.9, "Mostly Factual": 0.7, "Mixed": 0.45,
              "Low": 0.25, "Very Low": 0.05}
    for label, score in levels.items():
        source = await make_source(session, f"{label} Post", source_type="publisher", config={})
        await rate_source(session, source, reliability=score, label=label)
        await make_article(session, source, f"story from the {label} post")
    stray = await make_source(session, "Stray Post", source_type="publisher", config={})
    await make_article(session, stray, "story from the stray post")

    for label in levels:
        page = await web.get(f"/?{ANY_TIME}&mbfc={label.lower().replace(' ', '+')}")
        assert f"story from the {label} post" in page.text
        others = [other for other in levels if other != label]
        assert not any(f"story from the {other} post" in page.text for other in others)
        assert "stray post" not in page.text
    page = await web.get(f"/?{ANY_TIME}&mbfc=unrated")
    assert "story from the stray post" in page.text and "Very High post" not in page.text


async def test_band_edges_follow_mbfcs_numbers(web, session):
    # 1 - n/10 for n = 0, 1.9, 2.0, 4.4, 4.5, 6.4, 6.5, 8.4, 8.5, 10.
    cases = {0: "very high", 1.9: "high", 2.0: "mostly factual", 4.4: "mostly factual",
             4.5: "mixed", 6.4: "mixed", 6.5: "low", 8.4: "low", 8.5: "very low", 10: "very low"}
    for number in cases:
        await store(session, record(Source=f"Out {number}", **{
            "Source ID#": int(number * 10) + 1, "Factual Score": number,
            "Factual Reporting": "High", "Source URL": f"o{int(number * 10)}.example"}))
    for number in cases:
        source = await make_source(session, f"Out {number}", source_type="publisher", config={})
        await link_source(session, source)
        await session.commit()
        await make_article(session, source, f"article {number}")
    for number, band in cases.items():
        page = await web.get(f"/?{ANY_TIME}&mbfc={band.replace(' ', '+')}")
        assert f"article {number}" in page.text, (number, band)
        assert f"MBFC {band.title()}" in page.text


async def test_an_unknown_filter_value_is_ignored(web, session):
    source = await make_source(session, "Any Post", source_type="publisher", config={})
    await make_article(session, source, "any story")
    page = await web.get(f"/?{ANY_TIME}&mbfc=nonsense")
    assert page.status_code == 200 and "any story" in page.text


async def test_the_ratings_page_is_in_the_navigation(web):
    page = await web.get("/ratings")
    assert 'href="/ratings"' in page.text
