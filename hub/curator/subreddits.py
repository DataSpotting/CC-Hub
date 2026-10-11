"""The subreddits listed as trending boards, kept in the database.

Managed on the Trending page. ``REDDIT_SUBREDDITS`` only seeds the table, once:
after that the app is the source of truth, so removing one in the page sticks.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from curator.collectors.trend_feeds import POLITICS_SUBREDDITS
from curator.config import CuratorSettings
from curator.models import AppState, TrendSubreddit
from curator.timeutils import utcnow

CATEGORIES = ("news", "politics", "local", "general")
#: Reddit's own rule for a subreddit name.
VALID = re.compile(r"[A-Za-z0-9_]{2,21}")
SEEDED_KEY = "trend_subreddits_seeded"
#: Added to the seed because the operator asked for it; local news.
SEED_LOCAL = ("austin",)


class SubredditRejected(ValueError):
    pass


def clean_name(raw: str | None) -> str:
    """"r/Austin" -> "austin", or SubredditRejected."""
    name = re.sub(r"^/?r/", "", (raw or "").strip(), flags=re.IGNORECASE).strip("/ ")
    if not VALID.fullmatch(name):
        raise SubredditRejected(
            "A subreddit name is 2-21 letters, digits or underscores (r/ is optional)."
        )
    return name.lower()


def _seed_rows(settings: CuratorSettings) -> list[tuple[str, str]]:
    rows = [
        (name, "politics" if name in POLITICS_SUBREDDITS else "news") for name in settings.subreddits
    ]
    rows += [(name, "local") for name in SEED_LOCAL if name not in {n for n, _ in rows}]
    return rows


async def _is_seeded(session: AsyncSession) -> bool:
    return await session.get(AppState, SEEDED_KEY) is not None


async def active(
    session: AsyncSession, settings: CuratorSettings, *, seed: bool = True
) -> list[tuple[str, str]]:
    """``(name, category)`` of every active board, seeding the table the first time.

    With ``seed=False`` (a dry run writes nothing) an unseeded table answers
    with what the seed would have written.
    """
    if not await _is_seeded(session):
        if not seed:
            return _seed_rows(settings)
        for name, category in _seed_rows(settings):
            session.add(TrendSubreddit(name=name, category=category, is_active=True))
        session.add(AppState(key=SEEDED_KEY, value={"seeded": True}, updated_at=utcnow()))
        await session.commit()
    rows = await session.scalars(
        select(TrendSubreddit).where(TrendSubreddit.is_active.is_(True)).order_by(TrendSubreddit.name)
    )
    return [(r.name, r.category) for r in rows]


async def known_names(session: AsyncSession) -> set[str] | None:
    """Names of the active boards, or None while the table has never been
    seeded (then nothing is hidden)."""
    if not await _is_seeded(session):
        return None
    rows = await session.scalars(select(TrendSubreddit.name).where(TrendSubreddit.is_active.is_(True)))
    return set(rows)


async def listing(session: AsyncSession, settings: CuratorSettings) -> list[TrendSubreddit]:
    await active(session, settings)  # seeds
    return list((await session.scalars(select(TrendSubreddit).order_by(TrendSubreddit.name))).all())


async def add(session: AsyncSession, raw_name: str, category: str) -> TrendSubreddit:
    name = clean_name(raw_name)
    if category not in CATEGORIES:
        raise SubredditRejected("Choose news, politics, local or general.")
    if await session.scalar(select(TrendSubreddit.id).where(TrendSubreddit.name == name)):
        raise SubredditRejected(f"r/{name} is already listed.")
    row = TrendSubreddit(name=name, category=category, is_active=True)
    session.add(row)
    await session.commit()
    return row
