"""Asking the PC's page reader for an article this app could not read.

The reader lives in the curator's repository (``pagereader/``): a real Chrome on the
operator's PC, logged in to their subscriptions. Some sites refuse anything but a
person's browser -- The Atlantic answered 403 for a gift link, browser headers or
not, while the PC's Chrome read it whole (2026-12-05). ``article_text.read`` asks it
only after its own request was refused or came back short, and only when "Summarise
this link" is pressed. What comes back is judged exactly like a page fetched here.
The curator asks the same reader the same way (its ``curator/pcreader.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from hub.posting.config import settings

CONNECT_SECONDS = 5.0
#: The reader allows a page 75 seconds; this waits a little longer for its answer.
READ_SECONDS = 90.0
#: Larger than this is not an article page.
MAX_BODY_BYTES = 8_000_000


class ReaderUnavailable(Exception):
    """The reader could not be asked, or could not open the page. The message says why."""


@dataclass
class ReaderPage:
    status: int | None
    url: str
    html: str


def configured() -> bool:
    return bool(settings.reader_url.strip() and settings.reader_token.strip())


def _base() -> str:
    return settings.reader_url.strip().rstrip("/")


async def read(url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> ReaderPage:
    """The page at ``url`` as the PC's Chrome sees it. Raises ReaderUnavailable."""
    where = urlsplit(_base()).netloc or _base()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(READ_SECONDS, connect=CONNECT_SECONDS), transport=transport,
        ) as client:
            response = await client.post(
                f"{_base()}/read", json={"url": url},
                headers={"Authorization": f"Bearer {settings.reader_token.strip()}"},
            )
    except httpx.ConnectTimeout:
        raise ReaderUnavailable(f"the PC did not answer at {where} (it is off or asleep, "
                                "or a firewall is dropping the call).") from None
    except httpx.ConnectError:
        raise ReaderUnavailable(f"nothing is listening at {where}: the page reader is not "
                                "running on the PC.") from None
    except httpx.TimeoutException:
        raise ReaderUnavailable(f"the page reader took over {READ_SECONDS:g} seconds.") from None
    except httpx.HTTPError as exc:
        raise ReaderUnavailable(f"the PC could not be reached ({exc.__class__.__name__}).") from None
    if response.status_code == 401:
        raise ReaderUnavailable("the page reader refused the token (READER_TOKEN differs here "
                                "and on the PC).")
    if response.status_code == 503:
        raise ReaderUnavailable("the page reader has no READER_TOKEN set on the PC.")
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ReaderUnavailable(f"the page reader answered HTTP {response.status_code} with "
                                "something that is not its answer.")
    if response.status_code != 200:
        said = str(data.get("error") or f"HTTP {response.status_code}")[:300]
        raise ReaderUnavailable(f"the PC's Chrome could not read it: {said}")
    html = data.get("html")
    if not isinstance(html, str) or len(html) > MAX_BODY_BYTES:
        raise ReaderUnavailable("the page reader's answer had no usable page in it.")
    status = data.get("status")
    return ReaderPage(status=status if isinstance(status, int) else None,
                      url=str(data.get("url") or url), html=html)
