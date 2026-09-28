"""The Quotes page: unlimited pool, paginated display."""

from __future__ import annotations

import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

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
    from app.models import Quote

    overrides.setdefault("status", "active")
    rows = [
        Quote(text=f"Paginated quote {i}.", author_id=author.id, **overrides)
        for i in range(count)
    ]
    session.add_all(rows)
    await session.commit()
    return rows


async def test_more_than_fifty_quotes_are_paginated_not_truncated(client, session, author):
    """The pool itself is unbounded; only the page shown at once is capped."""
    await _make_quotes(session, author, 60)

    page1 = await client.get("/quotes")
    assert page1.status_code == 200
    assert "60 quotes" in page1.text
    assert "Page 1 of 2" in page1.text

    page2 = await client.get("/quotes", params={"page": 2})
    assert page2.status_code == 200
    assert "Page 2 of 2" in page2.text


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
    from app.models import Author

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
