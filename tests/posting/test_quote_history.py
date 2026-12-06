"""The Posted filters on the Quotes page, driven by published_posts."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from hub.posting.models import Author, PublishedPost, Quote, ScheduledPost
from hub.posting.timeutils import utcnow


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
    assert match
    return int(match.group(1))


def names(response) -> list[str]:
    """The quote texts on the page, in order."""
    return re.findall(r"(Quote [A-E])\b", response.text)


def _published(quote, platform, days_ago, post):
    return PublishedPost(
        post_id=post.id, platform=platform, external_id=f"{platform}-{quote.id}-{post.id}",
        posted_at=utcnow() - timedelta(days=days_ago), quote_id=quote.id, origin="system",
        status="live", content_type="quote", quote_text=quote.text,
    )


@pytest_asyncio.fixture
async def pool(session):
    author = Author(name="History Author", field="Poetry")
    session.add(author)
    await session.commit()
    quotes = {
        letter: Quote(text=f"Quote {letter}", author_id=author.id, status="active")
        for letter in "ABCDE"
    }
    session.add_all(quotes.values())
    posts = [
        ScheduledPost(
            source="manual", content_type="custom_text", custom_text="x",
            platforms={"bluesky": {}}, scheduled_time=utcnow(), status="posted",
            cooldown_days=0,
        )
        for _ in range(5)
    ]
    session.add_all(posts)
    await session.commit()
    for row in [*quotes.values(), *posts]:
        await session.refresh(row)
    p1, p2, p3, p4, p5 = posts

    rows = [
        # A: one post that reached bluesky and instagram 3 days ago, and another
        # on bluesky 20 days ago -- two posts, three platform sends.
        _published(quotes["A"], "bluesky", 3, p1),
        _published(quotes["A"], "instagram", 3, p1),
        _published(quotes["A"], "bluesky", 20, p2),
        # B: instagram 40 days ago
        _published(quotes["B"], "instagram", 40, p3),
        # C was posted by hand and D was taken down: neither counts as posted.
        _published(quotes["C"], "bluesky", 2, p4),
        _published(quotes["D"], "bluesky", 2, p5),
    ]
    rows[4].origin = "manual"
    rows[5].status = "removed"
    session.add_all(rows)
    await session.commit()
    return quotes


async def test_posted_and_never_posted(client, pool):
    assert total(await client.get("/quotes", params={"posted": "yes"})) == 2  # A and B
    never = await client.get("/quotes", params={"posted": "never"})
    assert total(never) == 3  # C (manual only), D (removed), E
    assert set(names(never)) == {"Quote C", "Quote D", "Quote E"}


async def test_by_platform(client, pool):
    only_bluesky = await client.get("/quotes", params={"platform": "bluesky"})
    assert set(names(only_bluesky)) == {"Quote A"}  # C and D do not count
    both = await client.get("/quotes", params={"platform": "instagram"})
    assert set(names(both)) == {"Quote A", "Quote B"}

    # "never posted to bluesky" includes the one that only went to instagram.
    never_bs = await client.get("/quotes", params={"posted": "never", "platform": "bluesky"})
    assert set(names(never_bs)) == {"Quote B", "Quote C", "Quote D", "Quote E"}


async def test_last_n_days_and_date_range(client, pool):
    assert set(names(await client.get("/quotes", params={"last_days": "7"}))) == {"Quote A"}
    assert set(names(await client.get("/quotes", params={"last_days": "30"}))) == {"Quote A"}
    assert set(names(await client.get("/quotes", params={"last_days": "60"}))) == {
        "Quote A", "Quote B"}

    day = lambda n: (utcnow() - timedelta(days=n)).strftime("%Y-%m-%d")  # noqa: E731
    ranged = await client.get(
        "/quotes", params={"posted_from": day(45), "posted_to": day(35)}
    )
    assert set(names(ranged)) == {"Quote B"}

    # Never posted *in the window*: A was posted, but not 45 to 35 days ago.
    quiet = await client.get(
        "/quotes",
        params={"posted": "never", "posted_from": day(45), "posted_to": day(35)},
    )
    assert "Quote A" in names(quiet) and "Quote B" not in names(quiet)


async def test_the_window_narrows_what_is_counted(client, pool):
    page = await client.get(
        "/quotes", params={"platform": "bluesky", "last_days": "7", "sort": "most_posted"}
    )
    assert total(page) == 1


async def test_sorting_by_times_posted(client, pool):
    most = names(await client.get("/quotes", params={"sort": "most_posted"}))
    assert most.index("Quote A") < most.index("Quote B") < most.index("Quote E")

    least = names(await client.get("/quotes", params={"sort": "least_posted"}))
    assert least.index("Quote E") < least.index("Quote B") < least.index("Quote A")

    recent = names(await client.get("/quotes", params={"sort": "recently_posted"}))
    # Never posted last, as MySQL put NULLs at the end of a descending sort
    # (PostgreSQL puts them first unless told otherwise).
    assert recent.index("Quote A") < recent.index("Quote B") < recent.index("Quote E")


async def test_the_history_column_counts_posts_not_platforms(client, pool):
    page = await client.get("/quotes", params={"posted": "yes"})
    # A went out in two posts, one of which reached two platforms.
    assert "2&times;" in page.text
    assert 'title="2 post(s) on bluesky"' in page.text
    assert 'title="1 post(s) on instagram"' in page.text


async def test_reset_cooldown_does_not_erase_history(client, session, pool):
    a = pool["A"]
    a_id = a.id
    a.last_posted = utcnow()
    a.times_posted = 2
    await session.commit()

    reset = await client.post(f"/api/quotes/{a_id}/reset-cooldown")
    assert reset.status_code == 200

    assert "Quote A" in names(await client.get("/quotes", params={"posted": "yes"}))
    assert "Quote A" not in names(await client.get("/quotes", params={"posted": "never"}))


async def test_blank_and_odd_values_are_not_errors(client, pool):
    blank = await client.get(
        "/quotes",
        params={"posted": "", "platform": "", "last_days": "", "posted_from": "",
                "posted_to": "", "sort": ""},
    )
    assert blank.status_code == 200 and total(blank) == 5

    odd = await client.get(
        "/quotes",
        params={"posted": "maybe", "platform": "myspace", "last_days": "soon",
                "posted_from": "yesterday", "posted_to": "31-12-2024"},
    )
    assert odd.status_code == 200 and total(odd) == 5  # nothing valid, nothing filtered


async def test_paging_keeps_the_posted_filters(client, session, pool):
    author = (await session.get(Quote, pool["A"].id)).author_id
    for n in range(60):
        session.add(Quote(text=f"Filler {n}", author_id=author, status="active"))
    await session.commit()

    page = await client.get("/quotes", params={"posted": "never", "platform": "bluesky", "last_days": "7"})
    assert "posted=never" in page.text and "platform=bluesky" in page.text and "last_days=7" in page.text
