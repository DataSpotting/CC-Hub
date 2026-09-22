#!/usr/bin/env python3
"""Create every table from the SQLAlchemy models.

For a fresh database. Once the schema is live, use Alembic for changes:
    alembic revision --autogenerate -m "describe change"
    alembic upgrade head

Usage:
    python scripts/init_db.py           # create missing tables
    python scripts/init_db.py --drop    # DESTRUCTIVE: drop everything first
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings  # noqa: E402
from app.database import Base, dispose_engine, engine  # noqa: E402
from app import models  # noqa: E402,F401  (import registers the models)


async def main(drop: bool) -> int:
    # Hide the password when echoing the target.
    safe_url = settings.database_url
    if "@" in safe_url:
        scheme, rest = safe_url.split("://", 1)
        creds, host = rest.split("@", 1)
        user = creds.split(":", 1)[0]
        safe_url = f"{scheme}://{user}:***@{host}"
    print(f"Target: {safe_url}")

    try:
        async with engine.begin() as conn:
            if drop:
                print("Dropping all tables...")
                await conn.run_sync(Base.metadata.drop_all)
            print("Creating tables...")
            await conn.run_sync(Base.metadata.create_all)

        created = ", ".join(sorted(Base.metadata.tables))
        print(f"Done. Tables: {created}")

        settings.ensure_media_dirs()
        print(f"Media directories ready under {settings.media_root}")

        missing = settings.missing_secrets()
        if missing:
            print(
                "\nStill to do before the app will start: set "
                + ", ".join(missing)
                + "\nGenerate them with: python scripts/gen_secrets.py"
            )
        return 0
    finally:
        # Must dispose inside this loop; the pooled connections belong to it.
        await dispose_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--drop",
        action="store_true",
        help="Drop all tables first. Destroys all data.",
    )
    args = parser.parse_args()

    if args.drop:
        confirm = input("This deletes ALL data. Type 'yes' to continue: ")
        if confirm.strip().lower() != "yes":
            print("Aborted.")
            raise SystemExit(1)

    raise SystemExit(asyncio.run(main(args.drop)))
