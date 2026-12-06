"""Turning a Google News link into the article's own address, for the curator.

Google News feed items link to ``news.google.com/rss/articles/<id>``, which opens the article
in a browser but should not be what a post links to. The exchange itself is the core's
(``hub.core.article_text.resolve_google``, shared with Compose's "Summarise this link"); it is
undocumented and may change, so a failure is never fatal: the draft says the link still needs
the article's own address, and the operator pastes it in.

Done when a post is drafted, not at collection, so it costs two requests per story worth
drafting rather than per article collected.
"""

from __future__ import annotations

import httpx

from hub.core.article_text import from_id, is_google_news, resolve_google  # noqa: F401

NEEDS_LINK_NOTE = (
    "The link is Google News's, not the article's own: open it, copy the "
    "article's address and paste it into this post before approving."
)


async def resolve(client: httpx.AsyncClient, url: str) -> str | None:
    """The article's own address, or None if Google would not say."""
    return await resolve_google(client, url)
