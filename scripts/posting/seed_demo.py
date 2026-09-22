#!/usr/bin/env python3
"""Load demo authors and quotes so the rotation is testable immediately.

Idempotent: re-running does not duplicate rows.

Usage:
    python scripts/seed_demo.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.database import dispose_engine, session_scope  # noqa: E402
from app.models import Author, Quote  # noqa: E402

DEMO_DATA: dict[str, tuple[str, list[str]]] = {
    "Martin Luther King Jr.": (
        "American civil rights leader, 1929-1968.",
        [
            "The time is always right to do what is right.",
            "Darkness cannot drive out darkness; only light can do that.",
            "Injustice anywhere is a threat to justice everywhere.",
            "Our lives begin to end the day we become silent about things that matter.",
            "Faith is taking the first step even when you don't see the whole staircase.",
            "The ultimate measure of a man is not where he stands in moments of "
            "comfort and convenience, but where he stands at times of challenge "
            "and controversy.",
            "We must accept finite disappointment, but never lose infinite hope.",
        ],
    ),
    "Maya Angelou": (
        "American poet and memoirist, 1928-2014.",
        [
            "If you don't like something, change it. If you can't change it, "
            "change your attitude.",
            "You may not control all the events that happen to you, but you can "
            "decide not to be reduced by them.",
            "Nothing will work unless you do.",
            "We may encounter many defeats but we must not be defeated.",
            "Try to be a rainbow in someone's cloud.",
            "I've learned that people will forget what you said, people will "
            "forget what you did, but people will never forget how you made "
            "them feel.",
        ],
    ),
    "Marcus Aurelius": (
        "Roman emperor and Stoic philosopher, 121-180.",
        [
            "You have power over your mind - not outside events. Realize this, "
            "and you will find strength.",
            "The happiness of your life depends upon the quality of your thoughts.",
            "Waste no more time arguing about what a good man should be. Be one.",
            "If it is not right, do not do it; if it is not true, do not say it.",
            "The best revenge is to be unlike him who performed the injury.",
            "Very little is needed to make a happy life; it is all within "
            "yourself, in your way of thinking.",
            "Everything we hear is an opinion, not a fact. Everything we see is "
            "a perspective, not the truth.",
        ],
    ),
}


async def main() -> int:
    try:
        return await _seed()
    finally:
        # Must dispose inside this loop; the pooled connections belong to it.
        await dispose_engine()


async def _seed() -> int:
    authors_added = quotes_added = 0

    async with session_scope() as session:
        for author_name, (biography, quote_texts) in DEMO_DATA.items():
            author = (
                await session.execute(
                    select(Author).where(Author.name == author_name)
                )
            ).scalar_one_or_none()

            if author is None:
                author = Author(name=author_name, biography=biography)
                session.add(author)
                await session.flush()  # assign author.id
                authors_added += 1

            existing = set(
                (
                    await session.execute(
                        select(Quote.text).where(Quote.author_id == author.id)
                    )
                )
                .scalars()
                .all()
            )

            for text in quote_texts:
                if text not in existing:
                    session.add(Quote(text=text, author_id=author.id, status="active"))
                    quotes_added += 1

    total_quotes = 0
    async with session_scope() as session:
        total_quotes = len(
            (await session.execute(select(Quote.id))).scalars().all()
        )

    print(f"Added {authors_added} author(s) and {quotes_added} quote(s).")
    print(f"Database now holds {total_quotes} quote(s).")
    print(
        "\nNo author images were seeded -- upload photos under /authors to see "
        "quote cards rendered over real backgrounds."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
