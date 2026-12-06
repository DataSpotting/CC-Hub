"""Copy the three old apps' data and files into the hub, once, at the cutover.

Reads; never writes to the old databases. The runbook (docs/cutover.md) has the steps around
it: the old stacks stopped, final backups taken, the dumps loaded into a throwaway MySQL
(deploy/docker/compose.import.yaml), `alembic upgrade head` on a fresh hub database, then:

    docker compose -f compose.yaml -f compose.import.yaml run --rm app \\
        python scripts/import_legacy.py \\
          --posting mysql://root@legacy-mysql/social_media_posting \\
          --metrics mysql://root@legacy-mysql/cypher_metrics \\
          --curator /import/curator/curator.db \\
          --posting-media /import/posting-media \\
          --curator-data /import/curator \\
          --dry-run

Without --dry-run it commits. The MySQL password is LEGACY_MYSQL_PASSWORD, not the URL, so it
is not on the command line. Each part is optional: import what you have. Files are copied after
the rows are committed (never in a dry run, which only counts them), into MEDIA_ROOT and
CURATOR_DATA_DIR; a file already there with the same size is skipped, so a run can be repeated
for the files after an interruption.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy.ext.asyncio import create_async_engine

from hub import legacy_import
from hub.curator.config import get_settings as curator_settings
from hub.posting.config import settings


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--posting", metavar="MYSQL_URL",
                        help="the posting app's database, e.g. mysql://root@legacy-mysql/social_media_posting")
    parser.add_argument("--metrics", metavar="MYSQL_URL",
                        help="the metrics app's database, e.g. mysql://root@legacy-mysql/cypher_metrics")
    parser.add_argument("--curator", metavar="SQLITE_FILE", type=Path,
                        help="the curator's SQLite file (a copy: it is opened read-only)")
    parser.add_argument("--posting-media", metavar="DIR", type=Path,
                        help="the posting app's media folder, copied into MEDIA_ROOT")
    parser.add_argument("--curator-data", metavar="DIR", type=Path,
                        help="the curator's data folder (media/, ratings/), copied into "
                             "CURATOR_DATA_DIR without its database files")
    parser.add_argument("--dry-run", action="store_true",
                        help="do everything, then roll back; files are only counted")
    parser.add_argument("--keep-broken-links", action="store_true",
                        help="commit even if some rows name rows that are not there")
    args = parser.parse_args()
    if not (args.posting or args.metrics or args.curator or args.posting_media
            or args.curator_data):
        parser.error("name at least one thing to import")
    return args


async def _rows(args: argparse.Namespace) -> bool:
    password = os.environ.get("LEGACY_MYSQL_PASSWORD", "")
    sources: dict[str, legacy_import.Source] = {}
    try:
        if args.posting:
            sources["posting"] = legacy_import.MySQLSource(args.posting, password)
        if args.curator:
            # A copy is read, in the curator's own (writable, roomy) data folder, and removed.
            scratch = curator_settings().curator_data_dir / ".legacy-import"
            sources["curator"] = legacy_import.SQLiteSource(args.curator, scratch)
        if args.metrics:
            sources["metrics"] = legacy_import.MySQLSource(args.metrics, password)
        if not sources:
            return True
        engine = create_async_engine(settings.database_url)
        try:
            report = await legacy_import.run(engine, sources, dry_run=args.dry_run,
                                                keep_broken_links=args.keep_broken_links)
        finally:
            await engine.dispose()
    finally:
        for source in sources.values():
            source.close()
    for line in report.lines():
        print(line)
    return not report.rolled_back or report.dry_run


def _files(args: argparse.Namespace) -> None:
    verb = "would copy" if args.dry_run else "copied"
    if args.posting_media:
        count = legacy_import.copy_files(args.posting_media, settings.media_root,
                                         dry_run=args.dry_run)
        print(f"posting media: {verb} {count} files into {settings.media_root}")
    if args.curator_data:
        target = curator_settings().curator_data_dir
        count = legacy_import.copy_files(args.curator_data, target,
                                         ignore=legacy_import.CURATOR_LEFT_BEHIND,
                                         dry_run=args.dry_run)
        print(f"curator data: {verb} {count} files into {target}")


def main() -> int:
    args = _arguments()
    if not asyncio.run(_rows(args)):
        print("Nothing was imported and no files were copied.")
        return 1
    _files(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
