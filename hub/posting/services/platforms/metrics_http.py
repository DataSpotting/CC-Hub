"""Helpers the adapters share for reading numbers and listing posts back.

Reading is not posting: a failure here never touches a post, so the flags are
simpler -- retryable (try again tomorrow) or not (a permission is missing, and
the message says which).
"""

from __future__ import annotations

from datetime import UTC, datetime
from html.parser import HTMLParser

import httpx

from hub.posting.services.platforms.base import PlatformError

#: How many pages of an account's posts one listing reads at most.
MAX_PAGES = 5


def parse_time(value) -> datetime | None:
    """ISO 8601 or Unix seconds, to naive UTC; None if it is neither."""
    if value is None or value == "":
        return None
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, UTC).replace(tzinfo=None)
    text = str(value).strip().replace("Z", "+00:00")
    # Meta writes +0000, which fromisoformat only reads from Python 3.11 on.
    if len(text) > 5 and text[-5] in "+-" and text[-4:].isdigit() and text[-3] != ":":
        text = text[:-2] + ":" + text[-2:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def http_error(platform: str, response: httpx.Response, action: str) -> PlatformError:
    status = response.status_code
    return PlatformError(
        f"{platform} answered {status} when {action}.",
        http_status=status,
        retryable=status == 429 or status >= 500,
        rate_limited=status == 429,
        response=response.text[:300],
    )


def network_error(platform: str, exc: httpx.RequestError, action: str) -> PlatformError:
    return PlatformError(f"Could not reach {platform} when {action}: {exc}", retryable=True)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p") and self.parts:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def strip_html(html: str | None) -> str:
    """Mastodon sends a status as HTML; the text is what we compare and show."""
    parser = _Text()
    parser.feed(html or "")
    return "".join(parser.parts).strip()


def as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
