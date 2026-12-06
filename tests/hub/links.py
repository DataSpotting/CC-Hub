"""What a mounted part's page may link to: its own prefix, or somewhere else entirely."""
from __future__ import annotations

import re

ADDRESS = re.compile(r'\b(?:href|action|src|formaction|data-trial-url)="([^"]*)"')


def stray_links(html: str, prefix: str, allowed: tuple[str, ...] = ()) -> list[str]:
    """Same-site addresses on the page that do not start with ``prefix``.

    An address that leaves the part on purpose (another part's header link) is in ``allowed``.
    """
    found = []
    for address in ADDRESS.findall(html):
        if not address.startswith("/") or address.startswith("//"):
            continue  # another site, a fragment, or relative
        if address == prefix or address.startswith(prefix + "/") or address in allowed:
            continue
        found.append(address)
    return found
