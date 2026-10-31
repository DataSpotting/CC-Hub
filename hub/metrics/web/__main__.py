"""``python -m cypher_metrics.web`` serves the dashboard (the ``web`` container).

Its password and keys are written into metrics.env by ``scripts/dashboard_setup.py``, run on
the server itself, so no secret passes through a terminal or a pipe.
"""
from __future__ import annotations

import logging
import sys


def serve() -> int:
    import uvicorn

    from ..config import get_settings
    from .app import create_app

    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if problems := settings.web_problems():
        for problem in problems:
            logging.error(problem)
        return 1
    uvicorn.run(create_app(settings), host=settings.web_host, port=settings.web_port, log_level="warning",
                access_log=False, proxy_headers=False, server_header=False)
    return 0


def main() -> int:
    if sys.argv[1:] not in ([], ["serve"]):
        print("Usage: python -m cypher_metrics.web [serve]", file=sys.stderr)
        return 2
    return serve()


if __name__ == "__main__":
    sys.exit(main())
