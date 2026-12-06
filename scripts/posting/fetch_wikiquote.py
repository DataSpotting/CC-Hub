#!/usr/bin/env python3
"""Fill the quote pool from Wikiquote.

Wikiquote has an API, is CC BY-SA, and permits automated access given a
descriptive User-Agent, which makes it a source you can re-run rather than a
one-off export.

Usage:
    python scripts/fetch_wikiquote.py --dry-run           # look, do not write
    python scripts/fetch_wikiquote.py                     # the curated list
    python scripts/fetch_wikiquote.py --authors mine.txt  # your own list
    python scripts/fetch_wikiquote.py --field Self-Help   # one field only
    python scripts/fetch_wikiquote.py --limit 40          # cap per author

An authors file is one per line, `Page Title | Field`, with the field
optional. Blank lines and lines starting with # are ignored.

Wikitext is not a data format, so expect the parser to leave some things
behind and to occasionally take something that is not a quote. Run it with
--dry-run first and read what it found.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import select

from hub.posting.database import SessionLocal, dispose_engine
from hub.posting.models import AUTHOR_FIELDS, Quote
from hub.posting.services import quote_service, wikiquote


def load_authors(path: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        title, _, field = line.partition("|")
        title, field = title.strip(), field.strip()
        if not title:
            continue
        if field and field not in AUTHOR_FIELDS:
            print(f"  line {number}: unknown field {field!r}, leaving it unset")
            field = ""
        entries.append((title, field))
    return entries


async def run(args: argparse.Namespace) -> int:
    if args.authors:
        wanted = load_authors(Path(args.authors))
    else:
        wanted = list(wikiquote.AUTHORS)

    if args.field:
        wanted = [(t, f) for t, f in wanted if f == args.field]
        if not wanted:
            print(f"No authors in the list have field {args.field!r}.")
            return 1

    print(f"{len(wanted)} author(s) to fetch. This is rate limited to one")
    print(f"request a second, so allow about {len(wanted)} seconds.\n")

    totals = {"fetched": 0, "created": 0, "duplicates": 0, "missing": 0}

    async with wikiquote.build_client() as client, SessionLocal() as session:
        for index, (title, field) in enumerate(wanted):
            if index:
                await asyncio.sleep(wikiquote.REQUEST_INTERVAL)

            quotes = await wikiquote.fetch_author(client, title)
            if not quotes:
                totals["missing"] += 1
                print(f"  {title:34} nothing usable found")
                continue

            if args.limit:
                quotes = quotes[: args.limit]
            totals["fetched"] += len(quotes)

            if args.dry_run:
                print(f"  {title:34} {len(quotes):4} quote(s)")
                for parsed in quotes[:2]:
                    preview = parsed.text[:88]
                    print(f"       · {preview}{'...' if len(parsed.text) > 88 else ''}")
                continue

            author = await quote_service.get_or_create_author(session, title)
            if field and author.field != field:
                author.field = field

            held = set(
                (
                    await session.execute(
                        select(Quote.text).where(Quote.author_id == author.id)
                    )
                )
                .scalars()
                .all()
            )

            created = 0
            for parsed in quotes:
                if parsed.text in held:
                    totals["duplicates"] += 1
                    continue
                held.add(parsed.text)
                session.add(
                    Quote(
                        text=parsed.text,
                        author_id=author.id,
                        source=(parsed.source or None),
                        status="active",
                    )
                )
                created += 1

            await session.commit()
            totals["created"] += created
            print(f"  {title:34} {created:4} new, {len(quotes) - created} already held")

    print()
    if args.dry_run:
        print(
            f"Dry run. {totals['fetched']} quote(s) found across "
            f"{len(wanted) - totals['missing']} author(s); nothing was written."
        )
    else:
        print(
            f"Added {totals['created']} quote(s). "
            f"{totals['duplicates']} already held, "
            f"{totals['missing']} author(s) yielded nothing."
        )

    if totals["missing"]:
        print("An author yielding nothing usually means the page title is wrong.")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--authors", help="File of 'Page Title | Field' lines.")
    parser.add_argument("--field", help="Only fetch authors with this field.")
    parser.add_argument(
        "--limit", type=int, default=0, help="Most quotes to take per author."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be added without writing anything.",
    )
    args = parser.parse_args()

    try:
        return asyncio.run(run(args))
    finally:
        asyncio.run(dispose_engine())


if __name__ == "__main__":
    raise SystemExit(main())
