"""Sends that overlap.

register() gives every overdue post the same run time, so a droplet that was
down comes back and fires its whole backlog inside one second. These are the
races that opens, driven the way the scheduler drives them: one session per
post, each loading its post before it waits its turn.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hub.posting.models import AuthorImage, PostLog, Quote, ScheduledPost
from hub.posting.services import posting_service
from hub.posting.timeutils import utcnow

pytestmark = pytest.mark.usefixtures("bind_app_sessionmaker")


async def _rank_quotes(session, quotes) -> None:
    """Give the pool a strict order, so the race is not left to RAND().

    select_quote breaks ties randomly, and a pool of never-posted quotes is
    nothing but ties -- overlapping sends would then often land on different
    quotes by luck and the bug would show up only some runs. Distinct
    times_posted, all well outside the cooldown, means there is exactly one
    correct pick at each step.
    """
    long_ago = utcnow() - timedelta(days=400)
    for rank, quote in enumerate(quotes):
        quote.last_posted = long_ago - timedelta(days=rank)
        quote.times_posted = rank
    await session.commit()


async def _make_quote_posts(
    session, count: int, *, content_type: str = "quote"
) -> list[int]:
    posts = [
        ScheduledPost(
            source="manual",
            content_type=content_type,
            platforms={"bluesky": {}},
            scheduled_time=utcnow(),
            status="processing",
            cooldown_days=180,
            max_retries=2,
        )
        for _ in range(count)
    ]
    session.add_all(posts)
    await session.commit()
    for post in posts:
        await session.refresh(post)
    return [post.id for post in posts]


async def _send_all(engine, post_ids: list[int]) -> None:
    """Fire every post at once, each on its own session, as _fire does."""
    maker = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def send(post_id: int) -> None:
        async with maker() as s:
            # Loading the post is the read that fixes this session's view of
            # the database, and it happens before the send waits its turn.
            # That ordering is the whole bug, so the test has to keep it.
            post = await s.get(ScheduledPost, post_id)
            await posting_service.execute_post(s, post, force_dry_run=True)

    await asyncio.gather(*(send(post_id) for post_id in post_ids))


async def _sum(session, column) -> int:
    return int(
        (await session.execute(select(func.coalesce(func.sum(column), 0)))).scalar_one()
    )


async def test_overlapping_sends_do_not_reuse_a_quote(engine, session, quotes):
    """Four posts firing together take four different quotes.

    The rotation orders by last_posted and times_posted, neither of which the
    send writes until a platform has accepted the post. A send that read the
    pool before that commit sees it untouched and picks the same quote again.
    """
    await _rank_quotes(session, quotes)
    post_ids = await _make_quote_posts(session, 4)

    await _send_all(engine, post_ids)

    await session.rollback()
    used = (
        (
            await session.execute(
                select(ScheduledPost.quote_id).where(ScheduledPost.status == "posted")
            )
        )
        .scalars()
        .all()
    )
    assert len(used) == 4, "every post should have gone out"
    assert len(set(used)) == 4, f"a quote was sent twice: {sorted(used)}"


async def test_overlapping_sends_count_every_use(engine, session, quotes):
    """times_posted gains exactly one per send, with no lost increments.

    Read-modify-write in Python would have two sessions read the same value and
    write the same one back, so a quote used twice would look used once -- and
    times_posted is part of the rotation's ordering, which makes an over-used
    quote look under-used and brings it round again.
    """
    await _rank_quotes(session, quotes)
    before = await _sum(session, Quote.times_posted)
    post_ids = await _make_quote_posts(session, 4)

    await _send_all(engine, post_ids)

    await session.rollback()
    sends = (
        await session.execute(
            select(func.count()).select_from(PostLog).where(PostLog.status == "success")
        )
    ).scalar_one()
    assert sends == 4
    gained = await _sum(session, Quote.times_posted) - before
    assert gained == sends, f"{sends} sends but times_posted gained {gained}"

    # And each of the four moved on its own, rather than one gaining four.
    used = (
        (
            await session.execute(
                select(ScheduledPost.quote_id).where(ScheduledPost.status == "posted")
            )
        )
        .scalars()
        .all()
    )
    fresh = (
        (
            await session.execute(
                select(Quote.id).where(
                    Quote.id.in_(used), Quote.last_posted > utcnow() - timedelta(hours=1)
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(fresh) == 4, f"only {len(fresh)} quotes had last_posted stamped"


async def test_overlapping_sends_rotate_author_photos(
    engine, session, quotes, author, tmp_path
):
    """The same race, on the photo pool.

    A photo is picked by last_used and only moves to the back once the post has
    gone out, so overlapping sends would put the same one on every card.
    """
    await _rank_quotes(session, quotes)
    for n in range(1, 5):
        path = tmp_path / f"author-{n}.png"
        Image.new("RGB", (900, 900), (40 * n, 60, 120)).save(path)
        session.add(
            AuthorImage(
                author_id=author.id,
                image_path=str(path),
                file_name=path.name,
                # Distinct last_used for the same reason as the quotes above:
                # select_author_image breaks ties with RAND() too.
                last_used=utcnow() - timedelta(days=100 - n),
                times_used=n,
            )
        )
    await session.commit()
    before = await _sum(session, AuthorImage.times_used)

    post_ids = await _make_quote_posts(session, 4, content_type="quote_image")
    await _send_all(engine, post_ids)

    await session.rollback()
    gained = await _sum(session, AuthorImage.times_used) - before
    assert gained == 4, f"four sends counted as {gained}"

    touched = (
        await session.execute(
            select(func.count())
            .select_from(AuthorImage)
            .where(AuthorImage.last_used > utcnow() - timedelta(hours=1))
        )
    ).scalar_one()
    assert touched == 4, f"the same photo was reused: only {touched} of four moved"
