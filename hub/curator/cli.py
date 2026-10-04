"""``python -m curator <command>``.

Run from the repository root, so ``curator`` is importable.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from curator import database
from curator.config import get_settings

STAGES = {
    "collect": ("collect",),
    "trends": ("trends",),
    "score": ("score",),
    "draft": ("draft",),
    "sync": ("sync",),
    "all": ("collect", "trends", "score", "draft", "sync"),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m curator", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database tables")
    sub.add_parser("seed", help="add the starting topics and sources")
    for name, text in (
        ("collect", "fetch every active source"),
        ("trends", "fetch Google Trends"),
        ("score", "score unscored articles with Ollama"),
        ("draft", "draft posts for high-scoring articles"),
        ("sync", "send approved posts to the droplet and read back results"),
        ("all", "collect, trends, score, draft, then sync"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--dry-run", action="store_true", help="fetch and report; write nothing")
        cmd.add_argument("--limit", type=int, help="articles to score (default SCORE_BATCH_SIZE)")
    prune = sub.add_parser("prune", help="remove old unrated articles")
    prune.add_argument("--dry-run", action="store_true")
    sub.add_parser("serve", help="run the web page, with the schedule inside it")
    return parser


def _print_cycle(report, *, dry_run: bool = False) -> None:
    if report.collection is not None:
        for source in report.collection.sources:
            if source.error:
                print(f"  ✗ {source.name}: {source.error}")
            elif dry_run:
                print(f"  ✓ {source.name}: {source.fetched} fetched")
            else:
                r = source.result
                print(
                    f"  ✓ {source.name}: {source.fetched} fetched, {r.stored} new, "
                    f"{r.duplicates} duplicates"
                )
        if not dry_run:
            totals = report.collection.totals
            print(f"Collected: {totals.stored} new, {totals.duplicates} duplicates.")
    if report.trends is not None:
        count, error = report.trends
        print(f"Trends: {error}" if error else f"Trends: {count} stored.")
    if report.scoring is not None:
        s = report.scoring
        for title, score in s.results:
            print(f"  {score:5.1f}  {title[:90]}")
        print(f"Scored: {s.scored}, unusable replies: {s.rejected}, errors: {s.errors}.")
        if s.stopped:
            print(f"Stopped early: {s.stopped}")
    if report.drafting is not None:
        d = report.drafting
        for title in d.titles:
            print(f"  drafted: {title[:90]}")
        print(f"Drafts: {d.drafted} new ({d.flagged} need a look), {d.failed} failed.")
        if d.stopped:
            print(f"Stopped early: {d.stopped}")
    if report.sync is not None:
        s = report.sync
        if s.sent is not None:
            print(
                f"Sent: {len(s.sent.queued)} handed over, {len(s.sent.refused)} refused, "
                f"{len(s.sent.waiting)} waiting for the droplet."
            )
        print(f"Still posting on the droplet: {s.still_queued}.")
        if s.error:
            print(f"Droplet: {s.error}")
    for note in report.notes or []:
        print(note)


async def _run(args) -> int:
    settings = get_settings()
    await database.init_db()
    try:
        if args.command == "init":
            print(f"Database ready at {settings.curator_db_path}")
        elif args.command == "seed":
            from curator.seed import seed

            async with database.sessionmaker()() as session:
                added = await seed(session, settings)
            print(f"Added {added['topics']} topics and {added['sources']} sources; "
                  f"updated {added['descriptions']} topic descriptions"
                  + (f"; turned off {added['retired']} old NewsAPI searches" if added.get("retired") else "")
                  + ".")
        elif args.command in STAGES:
            from curator.jobs import run_cycle

            if args.dry_run:
                print("Dry run: nothing will be written.")
            report = await run_cycle(
                settings, stages=STAGES[args.command], dry_run=args.dry_run,
                score_limit=args.limit,
            )
            _print_cycle(report, dry_run=args.dry_run)
        elif args.command == "prune":
            from curator.jobs import run_prune

            result = await run_prune(settings, dry_run=args.dry_run)
            verb = "Would prune" if args.dry_run else "Pruned"
            print(f"{verb} {result.articles} articles older than {settings.prune_after_days} days.")
    finally:
        await database.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.command == "serve":
        import uvicorn

        uvicorn.run(
            "curator.web:app",
            host=settings.curator_host,
            port=settings.curator_port,
            log_level=settings.log_level.lower(),
        )
        return 0
    # Windows consoles default to a code page that cannot print "✓".
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    return asyncio.run(_run(args))
