#!/usr/bin/env python3
"""Give every author who has no photo their Wikipedia lead image.

The Authors page has an "Import photo from Wikipedia" button for one author;
this does the same for all of them in one go. It only touches authors with no
photo at all -- uploaded or imported -- and only keeps images whose Commons
licence permits reuse (public domain, CC0, CC BY, CC BY-SA). The credit and
licence are stored with each photo and shown on the Authors page.

Usage:
    python scripts/fetch_author_photos.py --dry-run          # look, do not write
    python scripts/fetch_author_photos.py                    # every author without a photo
    python scripts/fetch_author_photos.py --field Politics   # one field only
    python scripts/fetch_author_photos.py --author "Zig Ziglar"   # one author, even if they have photos
    python scripts/fetch_author_photos.py --limit 10         # cap the run

Run it as the user the app runs as (www-data): it writes under media/authors/.

Lead images are chosen by Wikipedia, not by this script, so skim the Authors
page afterwards: now and then one is an artwork or shows the wrong subject.
The Remove button on each photo undoes it.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import httpx
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.database import SessionLocal, dispose_engine
from hub.posting.models import AUTHOR_FIELDS, Author
from hub.posting.services import wikipedia_images, wikiquote


async def run(args: argparse.Namespace) -> int:
    if args.field and args.field not in AUTHOR_FIELDS:
        print(f"{args.field!r} is not a field. Choose from: {', '.join(AUTHOR_FIELDS)}")
        return 1

    query = select(Author).order_by(Author.name)
    if args.author:
        query = query.where(Author.name == args.author)
    else:
        # Authors with no photo of any kind; one who has any is left alone.
        query = query.where(~Author.images.any())
    if args.field:
        query = query.where(Author.field == args.field)
    if args.limit:
        query = query.limit(args.limit)

    settings.ensure_media_dirs()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    totals = {"added": 0, "none": 0, "had": 0, "errors": 0}

    async with wikipedia_images.build_client() as client, SessionLocal() as session:
        authors = list((await session.execute(query)).unique().scalars().all())
        if not authors:
            print("No matching authors" + ("." if args.author else " without a photo."))
            return 1 if args.author else 0

        print(f"{len(authors)} author(s) to look up. This is rate limited to one")
        print(f"author a second, so allow about {len(authors)} seconds.\n")

        for index, author in enumerate(authors):
            if index:
                await asyncio.sleep(wikiquote.REQUEST_INTERVAL)

            try:
                if args.dry_run:
                    name, _url = await wikipedia_images.find_lead_image(client, author.name)
                    details = await wikipedia_images.fetch_licence(client, name)
                    licence = details["license"]
                    if not wikipedia_images.is_free_licence(licence):
                        raise wikipedia_images.NoFreeImage(
                            f"not freely licensed: {licence or 'no licence listed'}"
                        )
                    totals["added"] += 1
                    print(f"  {author.name:34} would add {name} ({licence})")
                    continue

                image = await wikipedia_images.import_author_photo(
                    session, client, author, max_bytes=max_bytes
                )
                totals["added"] += 1
                print(f"  {author.name:34} added ({image.license})")
            except wikipedia_images.AlreadyHavePhoto:
                totals["had"] += 1
                print(f"  {author.name:34} already has that photo")
            except wikipedia_images.NoFreeImage as exc:
                totals["none"] += 1
                print(f"  {author.name:34} nothing: {exc}")
            except (httpx.HTTPError, OSError) as exc:
                # One author's network trouble must not stop the other 75.
                totals["errors"] += 1
                print(f"  {author.name:34} error: {exc}")

    print()
    verb = "Would add" if args.dry_run else "Added"
    print(
        f"{verb} {totals['added']} photo(s). {totals['none']} had no usable image, "
        f"{totals['had']} already had it, {totals['errors']} failed."
    )
    if args.dry_run:
        print("Nothing was written. Re-run without --dry-run to save them.")
    else:
        print("Skim the Authors page: lead images are Wikipedia's pick, not ours.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--field", help="Only authors with this field.")
    parser.add_argument("--author", help="One author by exact name, even if they have photos.")
    parser.add_argument("--limit", type=int, default=0, help="Most authors to look up.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be added without downloading or writing anything.",
    )
    args = parser.parse_args()

    try:
        return asyncio.run(run(args))
    finally:
        asyncio.run(dispose_engine())


if __name__ == "__main__":
    raise SystemExit(main())
