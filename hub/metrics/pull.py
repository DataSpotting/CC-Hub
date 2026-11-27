"""Pull now: ``python -m cypher_metrics.pull [posting|youtube|curator]`` (all when no name is given).

``python -m cypher_metrics.pull youtube --from 2026-07-01`` also re-reads YouTube's daily numbers from
that day on, for rows an earlier run could not store (the cursor never moves back).
``python -m cypher_metrics.pull posting --reread`` reads every post and reading from the posting app
again, for fields an earlier pull did not keep.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from datetime import date

from . import vault
from .config import get_settings
from .db import make_engine
from .curator_client import CuratorClient, CuratorError
from .curator_puller import CuratorPuller
from .posting_client import PostingClient, PostingError
from .puller import Puller
from .youtube.client import YouTubeClient, YouTubeError
from .youtube.puller import YouTubePuller


async def reread_posting(engine) -> None:
    """Forget how far the posts and readings were read, so this pull reads them all again
    (both are upserts): fills fields an older pull did not keep."""
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.execute(text("DELETE c FROM pull_cursor c JOIN source s ON s.id = c.source_id "
                                "WHERE s.name = 'posting' AND c.stream IN ('posts', 'engagement')"))


async def pull_posting(reread: bool = False) -> int:
    engine = make_engine(get_settings())
    try:
        if reread:
            await reread_posting(engine)
        settings, _ = await vault.effective_settings(engine, get_settings())
        async with PostingClient(settings) as client:
            await client.ping()  # a wrong token or an API that is off says so here
            report = await Puller(engine, client, settings).run()
    except PostingError as exc:
        print(f"posting pull failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"posting: posts {report.posts}, readings {report.readings}, follower days {report.follower_days}, "
          f"comments {report.comments}, A/B tests {report.tests}")
    for stream, why in report.stopped.items():
        print(f"posting {stream} stopped: {why}", file=sys.stderr)
    return 0 if report.ok else 1


async def pull_curator() -> int:
    engine = make_engine(get_settings())
    try:
        settings, _ = await vault.effective_settings(engine, get_settings())
        async with CuratorClient(settings) as client:
            await client.ping()
            report = await CuratorPuller(engine, client).run()
    except CuratorError as exc:
        print(f"curator pull failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"curator: {report.posts} posts")
    for stream, why in report.stopped.items():
        print(f"curator {stream} stopped: {why}", file=sys.stderr)
    return 0 if report.ok else 1


async def pull_youtube(reread_from: date | None = None) -> int:
    engine = make_engine(get_settings())
    try:
        settings, _ = await vault.effective_settings(engine, get_settings())
        if settings.youtube_missing:
            print("YouTube is off. These settings are blank: " + ", ".join(settings.youtube_missing), file=sys.stderr)
            return 1
        async with YouTubeClient(settings) as client:
            report = await YouTubePuller(engine, client, settings, reread_from=reread_from).run()
    except YouTubeError as exc:
        print(f"youtube pull failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"youtube: {report.videos} videos, {report.daily_rows} daily rows, {report.classified} classified, "
          f"{report.detailed} detailed, {report.reach_rows} reach days, {len(report.skipped)} skipped")
    for step, why in report.stopped.items():
        print(f"youtube {step} stopped: {why}", file=sys.stderr)
    return 0 if report.ok else 1


USAGE = "Usage: python -m cypher_metrics.pull [posting [--reread] | youtube [--from YYYY-MM-DD] | curator]"


async def pull_once(which: str = "", reread_from: date | None = None, reread: bool = False) -> int:
    if which not in ("", "posting", "youtube", "curator"):
        print(USAGE, file=sys.stderr)
        return 2
    code = 0
    if which in ("", "posting"):
        code |= await pull_posting(reread)
    if which in ("", "youtube"):
        code |= await pull_youtube(reread_from)
    if which == "curator" or (which == "" and get_settings().curator_api_token):
        code |= await pull_curator()
    return code


def parse(args: list[str]) -> tuple[str, date | None, bool] | None:
    """(source, re-read YouTube from, re-read posting) from the command line, or None when it makes no sense."""
    which, reread_from = (args[0] if args and not args[0].startswith("-") else ""), None
    rest = args[1:] if which else args
    if rest == ["--reread"] and which == "posting":
        return which, None, True
    if rest:
        if len(rest) != 2 or rest[0] != "--from" or which != "youtube":
            return None
        try:
            reread_from = date.fromisoformat(rest[1])
        except ValueError:
            return None
    return which, reread_from, False


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parsed = parse(sys.argv[1:])
    if parsed is None:
        print(USAGE, file=sys.stderr)
        return 2
    return asyncio.run(pull_once(*parsed))


if __name__ == "__main__":
    sys.exit(main())
