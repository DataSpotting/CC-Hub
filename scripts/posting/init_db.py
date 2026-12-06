#!/usr/bin/env python3
"""Create every table from the SQLAlchemy models, for a fresh database.

The schema is then stamped as current, so Alembic takes over from here:
    alembic revision --autogenerate -m "describe change"
    alembic upgrade head

Usage:
    python scripts/posting/init_db.py           # create missing tables
    python scripts/posting/init_db.py --drop    # DESTRUCTIVE: drop everything first
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text

from hub.posting import models  # noqa: F401  (import registers the models)
from hub.posting.config import settings
from hub.posting.database import Base, dispose_engine, engine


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
            # The schema needs citext and unaccent before its tables, as the
            # Alembic baseline creates them; vector is for the curator's tables.
            for name in ("citext", "unaccent", "vector"):
                await conn.execute(text(f"CREATE EXTENSION IF NOT EXISTS {name}"))
            print("Creating tables...")
            await conn.run_sync(Base.metadata.create_all)

        created = ", ".join(sorted(Base.metadata.tables))
        print(f"Done. Tables: {created}")

        settings.ensure_media_dirs()
        print(f"Media directories ready under {settings.media_root}")
        return 0
    finally:
        # Must dispose inside this loop; the pooled connections belong to it.
        await dispose_engine()


def stamp_alembic() -> None:
    """Record the fresh schema as already up to date.

    create_all() builds the tables straight from the models, which leaves
    Alembic with no idea what it is looking at: alembic_version stays empty,
    so the next `alembic upgrade head` replays the initial migration and dies
    on "Table 'api_credentials' already exists". Nothing warns you until the
    first time you pull an update that carries a migration.

    Stamping here means a database created this way takes later migrations
    like any other deployment.

    Called from __main__, not from main(): migrations/env.py runs its own
    asyncio.run(), which cannot be nested inside one.
    """
    from alembic import command
    from alembic.config import Config

    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    command.stamp(config, "head")
    print("Alembic stamped at head; later migrations will apply cleanly.")


def report_missing_secrets() -> None:
    missing = settings.missing_secrets()
    if missing:
        print(
            "\nStill to do before the app will start: set "
            + ", ".join(missing)
            + "\nGenerate them with: python scripts/gen_secrets.py"
        )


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

    code = asyncio.run(main(args.drop))
    if code == 0:
        stamp_alembic()
        report_missing_secrets()
    raise SystemExit(code)
