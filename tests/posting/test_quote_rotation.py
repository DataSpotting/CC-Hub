"""Quote and author-photo rotation."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from hub.posting.models import AuthorImage, Quote
from hub.posting.services import quote_service
from hub.posting.timeutils import utcnow


async def test_picks_never_posted_quotes_first(session, quotes):
    """A quote that has never gone out beats one that has."""
    used, unused = quotes[0], quotes[1]
    used.last_posted = utcnow() - timedelta(days=400)
    used.times_posted = 1
    for other in quotes[2:]:
        other.status = "archived"
    unused.last_posted = None
    await session.commit()

    picked = await quote_service.select_quote(session, cooldown_days=180)
    assert picked.id == unused.id


async def test_respects_the_cooldown_window(session, quotes):
    """Quotes posted inside the window are not eligible."""
    for quote in quotes:
        quote.last_posted = utcnow() - timedelta(days=10)
    await session.commit()

    assert await quote_service.select_quote(session, cooldown_days=180) is None
    # Just outside the window, the same quotes become eligible again.
    assert await quote_service.select_quote(session, cooldown_days=5) is not None


async def test_prefers_least_used_among_eligible(session, quotes):
    """With everyone off cooldown, the least-used quote wins."""
    long_ago = utcnow() - timedelta(days=400)
    for index, quote in enumerate(quotes):
        quote.last_posted = long_ago
        quote.times_posted = 10 + index
    quotes[3].times_posted = 1
    await session.commit()

    picked = await quote_service.select_quote(session, cooldown_days=180)
    assert picked.id == quotes[3].id


async def test_whole_pool_is_used_before_any_repeat(session, quotes):
    """The point of the rotation: no repeat until the pool is exhausted."""
    seen: set[int] = set()

    for _ in range(len(quotes)):
        picked = await quote_service.select_quote(session, cooldown_days=180)
        assert picked is not None
        assert picked.id not in seen, "a quote repeated before the pool ran out"
        seen.add(picked.id)
        picked.last_posted = utcnow()
        picked.times_posted += 1
        await session.commit()

    assert len(seen) == len(quotes)
    # Pool now exhausted.
    assert await quote_service.select_quote(session, cooldown_days=180) is None


async def test_exhausted_pool_reports_when_it_recovers(session, quotes):
    posted_at = utcnow() - timedelta(days=100)
    for quote in quotes:
        quote.last_posted = posted_at
    await session.commit()

    status = await quote_service.pool_status(session, cooldown_days=180)
    assert status.exhausted
    assert status.available_now == 0
    assert status.total_active == len(quotes)
    assert status.next_available_at is not None
    # Recovers 180 days after the oldest post.
    assert abs((status.next_available_at - (posted_at + timedelta(days=180))).total_seconds()) < 2


async def test_archived_quotes_are_never_picked(session, quotes):
    for quote in quotes:
        quote.status = "archived"
    await session.commit()

    assert await quote_service.select_quote(session, cooldown_days=180) is None


async def test_author_filter_is_honoured(session, quotes, author):
    from hub.posting.models import Author

    other = Author(name="Someone Else")
    session.add(other)
    await session.commit()
    await session.refresh(other)

    only = Quote(text="Only theirs.", author_id=other.id, status="active")
    session.add(only)
    await session.commit()

    for _ in range(4):
        picked = await quote_service.select_quote(
            session, cooldown_days=180, author_id=other.id
        )
        assert picked.author_id == other.id


async def test_author_images_rotate_least_recently_used(session, author):
    images = [
        AuthorImage(author_id=author.id, image_path=f"/tmp/photo{i}.jpg")
        for i in range(3)
    ]
    session.add_all(images)
    await session.commit()

    picked_ids = []
    for _ in range(6):
        image = await quote_service.select_author_image(session, author.id)
        assert image is not None
        picked_ids.append(image.id)
        image.last_used = utcnow()
        image.times_used += 1
        await session.commit()

    counts = {
        row.id: row.times_used
        for row in (await session.execute(select(AuthorImage))).scalars()
    }
    # Six picks over three photos must land two each, not five-one-zero.
    assert sorted(counts.values()) == [2, 2, 2]


async def test_author_with_no_images_returns_none(session, author):
    assert await quote_service.select_author_image(session, author.id) is None


@pytest.mark.parametrize("name", ["", "   "])
async def test_blank_author_name_is_rejected(session, name):
    with pytest.raises(ValueError):
        await quote_service.get_or_create_author(session, name)


async def test_get_or_create_author_is_idempotent(session):
    first = await quote_service.get_or_create_author(session, "Repeated Name")
    await session.commit()
    second = await quote_service.get_or_create_author(session, "  Repeated Name  ")
    assert first.id == second.id


async def test_an_author_is_found_whatever_the_capitals(session):
    first = await quote_service.get_or_create_author(session, "Repeated Name")
    await session.commit()
    second = await quote_service.get_or_create_author(session, "repeated NAME")
    assert first.id == second.id


async def test_an_author_name_over_255_characters_is_refused_by_the_database(session):
    from sqlalchemy.exc import IntegrityError

    from hub.posting.models import Author

    session.add(Author(name="x" * 256))
    with pytest.raises(IntegrityError):
        await session.commit()


# --- length-aware selection ---
#
# An imported scrape runs to hundreds of characters. Without a cap the
# rotation happily picks a 700-character quote for a post that includes
# Bluesky, which rejects anything over 300 -- a failed post when a shorter
# quote was sitting right there.


async def test_a_quote_too_long_for_the_target_is_not_picked(session, author):
    from hub.posting.models import Quote

    session.add_all(
        [
            Quote(text="x" * 500, author_id=author.id, status="active"),
            Quote(text="Short enough.", author_id=author.id, status="active"),
        ]
    )
    await session.commit()

    picked = await quote_service.select_quote(session, max_chars=300)
    assert picked is not None
    assert picked.text == "Short enough."


async def test_the_cap_counts_the_attribution_too(session, author):
    """What gets posted is the quote in quotation marks with "— Name" after
    it, so measuring the bare quote would let a post over the line."""
    from hub.posting.models import Quote

    # Bare text fits 60; wrapper plus this author's name pushes it over.
    overhead = len(author.name) + quote_service.QUOTE_WRAPPER_CHARS
    session.add(Quote(text="y" * 60, author_id=author.id, status="active"))
    await session.commit()

    assert await quote_service.select_quote(session, max_chars=60) is None
    assert await quote_service.select_quote(session, max_chars=60 + overhead) is not None


async def test_no_cap_means_every_quote_stays_eligible(session, author):
    """A post with no capped platform must still reach the long quotes."""
    from hub.posting.models import Quote

    session.add(Quote(text="z" * 900, author_id=author.id, status="active"))
    await session.commit()

    assert await quote_service.select_quote(session, max_chars=None) is not None


async def test_pool_status_does_not_count_quotes_that_are_too_long(session, author):
    from hub.posting.models import Quote

    session.add_all(
        [
            Quote(text="w" * 500, author_id=author.id, status="active"),
            Quote(text="Short.", author_id=author.id, status="active"),
        ]
    )
    await session.commit()

    unbounded = await quote_service.pool_status(session)
    bounded = await quote_service.pool_status(session, max_chars=300)

    assert unbounded.total_active == 2
    assert bounded.total_active == 1, "the runway estimate counted an unusable quote"
    assert bounded.available_now == 1


def test_the_tightest_limit_across_platforms_wins():
    from hub.posting.services.platforms import registry

    # Bluesky 300, Mastodon 500, Reddit 40,000.
    assert registry.tightest_text_limit(["bluesky", "mastodon"]) == 300
    assert registry.tightest_text_limit(["mastodon", "reddit"]) == 500
    assert registry.tightest_text_limit(["reddit"]) == 40_000
    # Nothing to cap against is not the same as a cap of zero.
    assert registry.tightest_text_limit([]) is None
    assert registry.tightest_text_limit(["nonexistent"]) is None
