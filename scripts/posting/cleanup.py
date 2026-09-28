#!/usr/bin/env python3
"""Housekeeping for the droplet's disk.

Generated quote cards accumulate: one per quote per background per preset.
Left alone they will eventually fill a small droplet, so prune the old ones.
Cards are regenerated on demand, so deleting them loses nothing.

Run from cron, e.g. weekly:
    0 4 * * 0 /home/social-media-posting/venv/bin/python \
        /home/social-media-posting/scripts/cleanup.py --days 30

Usage:
    python scripts/cleanup.py                 # dry run, shows what would go
    python scripts/cleanup.py --apply         # actually delete
    python scripts/cleanup.py --days 7 --apply
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days", type=int, default=30, help="Delete cards older than this (default 30)"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete. Without this it only reports.",
    )
    args = parser.parse_args()

    directory = settings.generated_dir
    if not directory.is_dir():
        print(f"Nothing to do: {directory} does not exist.")
        return 0

    cutoff = time.time() - (args.days * 86400)
    stale: list[Path] = []
    kept = 0
    freed = 0

    for path in sorted(directory.glob("quote-*.jpg")):
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime < cutoff:
            stale.append(path)
            freed += stat.st_size
        else:
            kept += 1

    if not stale:
        print(f"No cards older than {args.days} days. {kept} kept.")
        return 0

    print(
        f"{len(stale)} card(s) older than {args.days} days, "
        f"{freed / 1024 / 1024:.1f} MB. {kept} newer card(s) kept."
    )

    if not args.apply:
        for path in stale[:10]:
            print(f"  would delete {path.name}")
        if len(stale) > 10:
            print(f"  ... and {len(stale) - 10} more")
        print("\nRe-run with --apply to delete.")
        return 0

    removed = 0
    for path in stale:
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            print(f"  could not remove {path.name}: {exc}", file=sys.stderr)

    print(f"Deleted {removed} card(s), freeing {freed / 1024 / 1024:.1f} MB.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
