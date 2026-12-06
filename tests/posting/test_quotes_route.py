"""The Quotes page: unlimited pool, paginated display."""

from __future__ import annotations

import pytest_asyncio
from httpx import ASGITransport, AsyncClient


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

    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def _make_quotes(session, author, count, **overrides):
    from hub.posting.models import Quote

    overrides.setdefault("status", "active")
    rows = [
        Quote(text=f"Paginated quote {i}.", author_id=author.id, **overrides)
        for i in range(count)
    ]
    session.add_all(rows)
    await session.commit()
    return rows


async def test_quotes_are_paginated_twenty_at_a_time_not_truncated(client, session, author):
    """The pool itself is unbounded; only the page shown at once is capped."""
    await _make_quotes(session, author, 60)

    page1 = await client.get("/quotes")
    assert page1.status_code == 200
    assert "60 quotes" in page1.text
    assert "Page 1 of 3" in page1.text
    assert page1.text.count("Paginated quote") == 20

    page2 = await client.get("/quotes", params={"page": 3})
    assert page2.status_code == 200
    assert "Page 3 of 3" in page2.text


async def test_per_page_can_be_raised_and_junk_falls_back_to_twenty(client, session, author):
    await _make_quotes(session, author, 60)

    fifty = await client.get("/quotes", params={"per_page": 50})
    assert "Page 1 of 2" in fifty.text
    assert fifty.text.count("Paginated quote") == 50

    junk = await client.get("/quotes", params={"per_page": 7})
    assert "Page 1 of 3" in junk.text


async def test_a_page_past_the_end_clamps_to_the_last_page(client, session, author):
    """Asking for a page beyond the last one shows the last page, not an
    empty table -- there is no pagination bar at all here, on purpose:
    with everything fitting on one page the template hides it."""
    await _make_quotes(session, author, 5)

    response = await client.get("/quotes", params={"page": 999})
    assert response.status_code == 200
    assert "5 quotes" in response.text
    assert "No quotes match" not in response.text


async def test_the_count_reflects_the_filters_not_the_whole_pool(client, session, author):
    from hub.posting.models import Author

    other = Author(name="Someone Else")
    session.add(other)
    await session.commit()
    await session.refresh(other)

    await _make_quotes(session, author, 3)
    await _make_quotes(session, other, 7)

    response = await client.get("/quotes", params={"author_id": author.id})
    assert response.status_code == 200
    assert "3 quotes" in response.text


async def test_an_archived_filter_only_counts_archived_quotes(client, session, author):
    await _make_quotes(session, author, 4, status="active")
    await _make_quotes(session, author, 2, status="archived")

    response = await client.get("/quotes", params={"show": "archived"})
    assert response.status_code == 200
    assert "2 quotes" in response.text


# --- char_count, field and length filters ---


async def test_char_count_follows_the_text_on_create_and_edit(session, author):
    from hub.posting.models import Quote

    quote = Quote(text="Twelve chars", author_id=author.id)
    session.add(quote)
    await session.commit()
    assert quote.char_count == 12

    quote.text = "Now a longer sentence."
    await session.commit()
    assert quote.char_count == len("Now a longer sentence.")


async def test_the_add_route_stores_a_char_count(client, session):
    from sqlalchemy import select

    from hub.posting.models import Quote

    await client.post(
        "/quotes/add",
        data={"author_name": "Counter Author", "text": "Exactly this text."},
    )
    await session.rollback()
    quote = (await session.execute(select(Quote))).scalars().one()
    assert quote.char_count == len("Exactly this text.")


async def _two_authors_with_lengths(session):
    from hub.posting.models import Author, Quote

    stoic = Author(name="Field Stoic", field="Philosophy")
    plain = Author(name="Field Nobody")
    session.add_all([stoic, plain])
    await session.commit()
    session.add_all(
        [
            Quote(text="short one here", author_id=stoic.id, status="active"),
            Quote(text="x" * 200, author_id=stoic.id, status="active"),
            Quote(text="y" * 400, author_id=plain.id, status="active"),
        ]
    )
    await session.commit()


async def test_filtering_by_field_and_by_not_set(client, session):
    await _two_authors_with_lengths(session)

    philosophy = await client.get("/quotes", params={"field": "Philosophy"})
    assert "2 quotes" in philosophy.text

    unset = await client.get("/quotes", params={"field": "none"})
    assert "1 quote<" in unset.text or "1 quote\n" in unset.text or ">1 quote" in unset.text

    junk = await client.get("/quotes", params={"field": "Not A Field"})
    assert "3 quotes" in junk.text  # an unknown value filters nothing


async def test_filtering_by_length(client, session):
    await _two_authors_with_lengths(session)

    over = await client.get("/quotes", params={"min_chars": 100})
    assert "2 quotes" in over.text

    window = await client.get("/quotes", params={"min_chars": 100, "max_chars": 300})
    assert ">1 quote" in window.text

    # Blank boxes, as a browser submits them, mean no limit rather than a 422.
    blank = await client.get("/quotes", params={"min_chars": "", "max_chars": ""})
    assert blank.status_code == 200
    assert "3 quotes" in blank.text


async def test_length_and_field_filters_combine_and_survive_paging(client, session):
    await _two_authors_with_lengths(session)

    response = await client.get(
        "/quotes", params={"field": "Philosophy", "min_chars": 100, "sort": "longest"}
    )
    assert ">1 quote" in response.text


async def test_sorting_by_length(client, session):
    await _two_authors_with_lengths(session)

    longest = await client.get("/quotes", params={"sort": "longest"})
    assert longest.text.index("y" * 400) < longest.text.index("short one here")

    shortest = await client.get("/quotes", params={"sort": "shortest"})
    assert shortest.text.index("short one here") < shortest.text.index("y" * 400)


async def test_the_authors_page_sets_a_field(client, session, author):
    from hub.posting.models import Author

    author_id = author.id  # read before any rollback expires the instance
    response = await client.post(f"/authors/{author_id}/field", data={"field": "Economics"})
    assert response.status_code == 303
    await session.rollback()
    assert (await session.get(Author, author_id)).field == "Economics"

    await client.post(f"/authors/{author_id}/field", data={"field": ""})
    await session.rollback()
    assert (await session.get(Author, author_id)).field is None

    rejected = await client.post(f"/authors/{author_id}/field", data={"field": "Made Up"})
    assert "not+a+known+field" in rejected.headers["location"].lower() or "known" in rejected.headers["location"]
    await session.rollback()
    assert (await session.get(Author, author_id)).field is None


async def test_the_filter_form_as_a_browser_submits_it(client, session, author):
    """Untouched selects and boxes arrive as empty strings, not missing
    parameters. author_id= used to be a 422."""
    await _make_quotes(session, author, 3)

    blank = await client.get(
        "/quotes",
        params={"q": "", "author_id": "", "field": "", "min_chars": "",
                "max_chars": "", "sort": "", "show": "active"},
    )
    assert blank.status_code == 200
    assert "3 quotes" in blank.text

    junk = await client.get("/quotes", params={"author_id": "abc"})
    assert junk.status_code == 200

    author_id = author.id
    picked = await client.get("/quotes", params={"author_id": str(author_id)})
    assert "3 quotes" in picked.text


async def test_adding_a_quote_for_a_new_author_saves_their_details(client, session):
    from sqlalchemy import select

    from hub.posting.models import Author

    response = await client.post(
        "/quotes/add",
        data={
            "text": "A brand new line.",
            "author_name": "Brand New Person",
            "biography": "Wrote things",
            "field": "Poetry",
            "bulk": "",
        },
    )
    assert response.status_code == 303

    await session.rollback()
    author = (
        await session.execute(select(Author).where(Author.name == "Brand New Person"))
    ).scalar_one()
    assert author.biography == "Wrote things"
    assert author.field == "Poetry"


async def test_details_sent_for_an_existing_author_are_ignored(client, session, author):
    from hub.posting.models import AUTHOR_FIELDS

    await client.post(
        "/quotes/add",
        data={
            "text": "Another line.",
            "author_name": author.name,
            "biography": "Overwritten?",
            "field": AUTHOR_FIELDS[0],
            "bulk": "",
        },
    )
    await session.rollback()
    await session.refresh(author)
    assert author.biography == "For tests"
    assert author.field is None


async def test_an_unknown_field_is_rejected_before_anything_is_created(client, session):
    from sqlalchemy import select

    from hub.posting.models import Author

    response = await client.post(
        "/quotes/add",
        data={"text": "x", "author_name": "Nobody Yet", "field": "Astrology", "bulk": ""},
    )
    assert response.status_code == 303
    await session.rollback()
    assert (
        await session.execute(select(Author).where(Author.name == "Nobody Yet"))
    ).first() is None


async def test_the_add_and_import_cards_sit_below_the_quotes(client, session, author):
    page = (await client.get("/quotes")).text
    assert page.index('id="results"') < page.index('id="add-quotes"') < page.index('id="import-csv"')
