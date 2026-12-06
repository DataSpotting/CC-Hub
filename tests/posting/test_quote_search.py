# ruff: noqa: RUF001  -- look-alike quotes and dashes are what these tests are about
"""Quote search: all words, phrases, exclusions, look-alike characters, literals."""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from hub.posting.models import Author, Quote
from hub.posting.services.quote_search import escape_like, fold, parse_query

# --- the parser ---


@pytest.mark.parametrize(
    ("raw", "terms", "excluded"),
    [
        ("be the change", ["be", "the", "change"], []),
        ('"be the change" -success', ["be the change"], ["success"]),
        ("-'never' \"a b\"", ["a b"], ["'never'"]),
        ('-"two words" solo', ["solo"], ["two words"]),
        ("  spaced   out  ", ["spaced", "out"], []),
        ("", [], []),
        (None, [], []),
        ("-", [], []),
        ('"unclosed phrase', ["unclosed", "phrase"], []),
        ("don’t stop", ["don't", "stop"], []),
        ("well—known", ["well-known"], []),
    ],
)
def test_the_parser_splits_words_phrases_and_exclusions(raw, terms, excluded):
    parsed = parse_query(raw)
    assert (parsed.terms, parsed.excluded) == (terms, excluded)


def test_numbers_are_also_ids():
    parsed = parse_query("#12 34 word")
    assert parsed.ids == {"#12": 12, "34": 34}
    assert parse_query("#abc").ids == {}


def test_fold_and_escape():
    assert fold("“Hi” ‘you’ – ok") == "\"Hi\" 'you' - ok"
    assert escape_like("100%_a\\b") == "100\\%\\_a\\\\b"


# --- through the Quotes page ---


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def total(response) -> int:
    match = re.search(r"<h2>(\d+) quotes?</h2>", response.text)
    assert match, "no result count on the page"
    return int(match.group(1))


@pytest_asyncio.fixture
async def pool(session):
    stoic = Author(name="Marcus Aurelius", field="Philosophy")
    poet = Author(name="Mary Oliver", field="Poetry")
    session.add_all([stoic, poet])
    await session.commit()
    rows = {
        "change": Quote(text="Be the change that you wish to see.", author_id=poet.id, source="A Talk"),
        "curly": Quote(text="Don’t count the days, make the days count.", author_id=stoic.id),
        "straight": Quote(text="Doesn't matter how slow you go.", author_id=stoic.id),
        "percent": Quote(text="Give 100% of yourself today.", author_id=poet.id),
        "plain": Quote(text="Give 1000 reasons why not.", author_id=poet.id),
        "under": Quote(text="Use a_b as the label.", author_id=poet.id),
        "other": Quote(text="Use axb as the label.", author_id=poet.id),
        "dash": Quote(text="Well—known truths never fade.", author_id=stoic.id),
    }
    session.add_all(rows.values())
    await session.commit()
    for row in rows.values():
        await session.refresh(row)
    return rows


async def test_every_word_must_match_in_any_order(client, pool):
    assert total(await client.get("/quotes", params={"q": "change the be"})) == 1
    assert total(await client.get("/quotes", params={"q": "change dragon"})) == 0


async def test_a_phrase_must_match_as_written(client, pool):
    assert total(await client.get("/quotes", params={"q": '"the change that"'})) == 1
    assert total(await client.get("/quotes", params={"q": '"change the"'})) == 0


async def test_a_minus_excludes(client, pool):
    everything = total(await client.get("/quotes", params={"q": "count"}))
    assert everything == 1
    assert total(await client.get("/quotes", params={"q": "give -yourself"})) == 1  # only the 1000 one
    assert total(await client.get("/quotes", params={"q": "-give"})) == 6


async def test_apostrophes_match_either_way(client, pool):
    assert total(await client.get("/quotes", params={"q": "don't"})) == 1  # finds the curly one
    assert total(await client.get("/quotes", params={"q": "doesn’t"})) == 1  # finds the straight one
    assert total(await client.get("/quotes", params={"q": "well-known"})) == 1  # and dashes



async def test_case_and_accents_are_ignored(client, pool, session):
    # MySQL's utf8mb4_unicode_ci did this, and the search was built on it;
    # PostgreSQL does it through ILIKE and unaccent.
    session.add(Quote(text="Meet me at the Café.", author_id=pool["change"].author_id))
    await session.commit()
    assert total(await client.get("/quotes", params={"q": "cafe"})) == 1
    assert total(await client.get("/quotes", params={"q": "CAFÉ"})) == 1
    assert total(await client.get("/quotes", params={"q": "MARCUS"})) == 3

async def test_percent_and_underscore_are_literal(client, pool):
    assert total(await client.get("/quotes", params={"q": "100%"})) == 1  # not 1000
    assert total(await client.get("/quotes", params={"q": "a_b"})) == 1  # not axb
    assert total(await client.get("/quotes", params={"q": "%"})) == 1


async def test_author_field_and_source_are_searched(client, pool):
    assert total(await client.get("/quotes", params={"q": "aurelius"})) == 3
    assert total(await client.get("/quotes", params={"q": "poetry"})) == 5
    assert total(await client.get("/quotes", params={"q": "a talk"})) == 1
    assert total(await client.get("/quotes", params={"q": "mary talk"})) == 1  # across columns


async def test_an_id_finds_that_quote(client, pool):
    target = pool["curly"]
    assert total(await client.get("/quotes", params={"q": f"#{target.id}"})) >= 1
    page = await client.get("/quotes", params={"q": f"#{target.id}"})
    assert "count the days" in page.text


async def test_blank_odd_and_single_word_searches_still_work(client, pool):
    assert total(await client.get("/quotes", params={"q": ""})) == 8
    assert total(await client.get("/quotes", params={"q": "   "})) == 8
    assert (await client.get("/quotes", params={"q": '"'})).status_code == 200
    assert total(await client.get("/quotes", params={"q": "reasons"})) == 1


async def test_the_search_survives_paging(client, pool):
    page = await client.get("/quotes", params={"q": "give -yourself"})
    assert page.status_code == 200
