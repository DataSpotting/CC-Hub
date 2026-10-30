"""Pull now: ``python -m cypher_metrics.pull [posting|youtube]`` (both when no name is given)."""
from __future__ import annotations

import asyncio
import logging
import sys

from .config import get_settings
from .db import make_engine
from .posting_client import PostingClient, PostingError
from .puller import Puller
from .youtube.client import YouTubeClient, YouTubeError
from .youtube.puller import YouTubePuller


async def pull_posting() -> int:
    settings = get_settings()
    engine = make_engine(settings)
    try:
        async with PostingClient(settings) as client:
            await client.ping()  # a wrong token or an API that is off says so here
            report = await Puller(engine, client, settings).run()
    except PostingError as exc:
        print(f"posting pull failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"posting: posts {report.posts}, readings {report.readings}, follower days {report.follower_days}")
    for stream, why in report.stopped.items():
        print(f"posting {stream} stopped: {why}", file=sys.stderr)
    return 0 if report.ok else 1


async def pull_youtube() -> int:
    settings = get_settings()
    if settings.youtube_missing:
        print("YouTube is off. These settings are blank: " + ", ".join(settings.youtube_missing), file=sys.stderr)
        return 1
    engine = make_engine(settings)
    try:
        async with YouTubeClient(settings) as client:
            report = await YouTubePuller(engine, client, settings).run()
    except YouTubeError as exc:
        print(f"youtube pull failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"youtube: {report.videos} videos, {report.daily_rows} daily rows, {report.classified} classified, "
          f"{report.detailed} detailed, {len(report.skipped)} skipped")
    for step, why in report.stopped.items():
        print(f"youtube {step} stopped: {why}", file=sys.stderr)
    return 0 if report.ok else 1


async def pull_once(which: str = "") -> int:
    steps = {"posting": pull_posting, "youtube": pull_youtube}
    if which and which not in steps:
        print("Usage: python -m cypher_metrics.pull [posting|youtube]", file=sys.stderr)
        return 2
    code = 0
    for name, step in steps.items():
        if which in ("", name):
            code |= await step()
    return code


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(pull_once(sys.argv[1] if len(sys.argv) > 1 else ""))


if __name__ == "__main__":
    sys.exit(main())
