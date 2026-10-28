"""One pull from the posting app: ``cypher-metrics-pull`` (or python -m cypher_metrics.pull)."""
from __future__ import annotations

import asyncio
import logging
import sys

from .config import get_settings
from .db import make_engine
from .posting_client import PostingClient, PostingError
from .puller import Puller


async def pull_once() -> int:
    settings = get_settings()
    engine = make_engine(settings)
    try:
        async with PostingClient(settings) as client:
            await client.ping()  # a wrong token or an API that is off says so here
            report = await Puller(engine, client, settings).run()
    except PostingError as exc:
        print(f"pull failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"posts {report.posts}, readings {report.readings}, follower days {report.follower_days}")
    for stream, why in report.stopped.items():
        print(f"{stream} stopped: {why}", file=sys.stderr)
    return 0 if report.ok else 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(pull_once())


if __name__ == "__main__":
    sys.exit(main())
