"""Container health check: exit 0 while the run loop is alive.

Kept free of imports beyond the standard library, because Docker runs it every
minute. The loop touches the heartbeat file each minute; a stale file means it
is stuck or gone. It does not say whether the last pull worked (the log and
reading_run do).
"""
import os
import sys
import time

HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "/tmp/heartbeat")
MAX_AGE = 180  # seconds; the loop touches it every 60


def healthy(path: str = HEARTBEAT_FILE, now: float | None = None) -> bool:
    try:
        return (now if now is not None else time.time()) - os.stat(path).st_mtime < MAX_AGE
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if healthy() else 1)
