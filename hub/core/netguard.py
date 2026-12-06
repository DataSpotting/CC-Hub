"""Whether an address may be fetched: the one public-address check in the hub.

Three things fetch an address that came from outside -- a news story's page for a summary
(``article_text``), the page and image behind a Bluesky link card, and the PC's page reader's
target -- and what comes back becomes a public post. Without this check a link could point the
hub at the router, the home network or another container and have the answer posted. Every
address a name resolves to must be public, or a host that also resolves to 192.168.x.x would
pass. Redirects are followed by hand by each caller so that every hop is asked here first.

Posting's article reader, its Bluesky cards and the curator's full-text reader each had a copy
of this until phase 5. (A DNS answer that changes between this check and httpx's own lookup is
not covered; pinning the address would need a transport of its own.)
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


async def resolve_addresses(host: str) -> list[str]:
    """Every address ``host`` resolves to. A function so tests can swap it."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def why_not_public(url: str) -> str | None:
    """Why ``url`` may not be fetched, or None: http(s) on the usual ports, to a host whose
    every address is public. A name that cannot be looked up is said as such -- reported as
    "not public", a DNS fault on the server read as a refusal of the address."""
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "its address is not a web page (http:// or https://)."
    try:
        if parts.port not in (None, 80, 443):
            return "its address is not a public web page (an unusual port)."
    except ValueError:
        return "its address is not a valid web address."
    try:
        addresses = await resolve_addresses(parts.hostname)
    except (OSError, UnicodeError) as exc:
        logger.info("Could not look up %s: %s", parts.hostname, exc)
        return (f"{parts.hostname} could not be looked up from this server (DNS). Check the "
                "address; if it opens in your browser, the server's DNS is at fault.")
    try:
        public = bool(addresses) and all(
            ipaddress.ip_address(address.split("%")[0]).is_global for address in addresses
        )
    except ValueError:
        public = False
    return None if public else "its address is not a public web page."


async def is_public(url: str) -> bool:
    return await why_not_public(url) is None
