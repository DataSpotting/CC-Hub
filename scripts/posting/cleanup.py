#!/usr/bin/env python3
"""Housekeeping for the server's disk.

Three things accumulate under MEDIA_ROOT and are pruned here:

* rendered quote cards (regenerated on demand, so deleting them loses nothing),
* uploaded photos whose post has finished, been cancelled or skipped, failed
  long ago, or that no post refers to at all,
* the sendable copies an image post makes.

A photo belonging to a pending or processing post is never touched.

It reads the database to know which posts still need their files, so run it
inside the app container, as the app's own user. From root's crontab, e.g.
weekly (deploy/docker/README.md):
    0 4 * * 0 cd /srv/stacks/posting && \
        docker compose exec -T app python scripts/cleanup.py --days 30 --apply

Usage:
    python scripts/cleanup.py                 # dry run, shows what would go
    python scripts/cleanup.py --apply         # actually delete
    python scripts/cleanup.py --days 7 --apply
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hub.posting.database import SessionLocal, dispose_engine
from hub.posting.services import housekeeping


async def run(args: argparse.Namespace) -> int:
    try:
        async with SessionLocal() as session:
            plan = await housekeeping.plan_cleanup(session, days=args.days)
    finally:
        # In this loop, not a second asyncio.run(): the pooled connection was
        # opened here, and closing it from another loop printed a traceback
        # ("Event loop is closed") at the end of every run.
        await dispose_engine()

    if not plan.total:
        print(f"Nothing older than {args.days} days to remove.", end="")
        print(f" {plan.protected} kept for posts still to send." if plan.protected else "")
        return 0

    print(f"Older than {args.days} days:")
    for label, group in plan.groups.items():
        size = sum(c.size for c in group)
        print(f"  {len(group):5} {label:18} {size / 1024 / 1024:8.1f} MB")
    print(f"  {plan.total:5} total{'':13} {plan.bytes / 1024 / 1024:8.1f} MB")
    if plan.protected:
        print(f"  {plan.protected} more kept because a pending post still needs them.")

    if not args.apply:
        for group in plan.groups.values():
            for candidate in group[:5]:
                print(f"  would delete {candidate.path.name}")
        print("\nRe-run with --apply to delete.")
        return 0

    removed, freed = housekeeping.apply_cleanup(plan)
    print(f"\nDeleted {removed} file(s), freeing {freed / 1024 / 1024:.1f} MB.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days", type=int, default=30, help="Delete files older than this (default 30)"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete. Without this it only reports.",
    )
    args = parser.parse_args()

    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
