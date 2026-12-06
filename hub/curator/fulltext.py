"""The curator's binding of the hub's article reader (``hub.core.article_text``), and the
text it keeps.

A Google News search gives little more than a headline, so a summary written from what
collection stored would be mostly invented. When a summary is drafted the article's page is
read -- from the address the operator pasted into the post's Link box, else the article's, with
a Google News link first traded for the article's own (``links``). The rules (public addresses
only, "Couldn't read full article" for anything less than the whole, the PC's Chrome asked when
a site refuses) are the core's, shared with Compose; the wording here names the Link box.

The text is kept on the article (``Article.full_text``) so trying another tone or model does
not fetch the page again, and cleared a few hours later (``prune_text``): only a drafting
session needs it.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.core import article_text as reader
from hub.core import pagereader
from hub.core.article_text import (  # noqa: F401 -- the curator's names for them
    PAYWALL_TRUST,
    UNREADABLE,
    ArticleUnreadable,
)
from hub.curator import links
from hub.curator.config import CuratorSettings, get_settings
from hub.curator.models import Article
from hub.curator.timeutils import utcnow

#: Text fetched longer ago than this is cleared by each prune; younger text is
#: left for a drafting session that may still be going.
KEEP_FOR = timedelta(hours=1)
#: The prune runs this often, on a fixed schedule and from every cycle when the
#: last one is this old (``jobs.prune_text_if_due``).
PRUNE_EVERY = timedelta(hours=6)
LAST_PRUNE_KEY = "last_text_prune"


def page_reader(settings: CuratorSettings | None = None) -> pagereader.Reader:
    settings = settings or get_settings()
    return pagereader.Reader(settings.reader_url, settings.reader_token)


async def fetch_text(url: str, *, transport: httpx.AsyncBaseTransport | None = None,
                     settings: CuratorSettings | None = None) -> str:
    """The article's main text at ``url``: fetched here, and when the site refuses
    this app or sends too little, read by the PC's Chrome if one is set up. Raises
    ArticleUnreadable."""
    page = await reader.read_page(url, reader.DRAFT, reader=page_reader(settings),
                                  transport=transport)
    return page.text


async def address_to_read(client: httpx.AsyncClient, article: Article, link: str | None) -> str:
    """Where to read the article: the pasted link, else the article's own address,
    with a Google News link traded for the article's. Raises ArticleUnreadable."""
    url = (link or "").strip() or article.url
    if links.is_google_news(url):
        resolved = await links.resolve(client, url)
        if not resolved:
            raise ArticleUnreadable(
                "Google News would not give the article's own address. Open the story, copy "
                "its address into the Link box, and press Redraft."
            )
        url = resolved
    return url


async def text_for(
    session: AsyncSession,
    client: httpx.AsyncClient,
    article: Article,
    link: str | None = None,
    *,
    now: datetime | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """The article's full text: kept from an earlier fetch of the same address,
    else fetched now and kept. Commits. Raises ArticleUnreadable -- a failure is
    not kept, so a pasted address is tried at once."""
    # Asked for explicitly: the column is deferred, and a lazy load cannot run here.
    kept = (await session.execute(
        select(Article.full_text, Article.full_text_url).where(Article.id == article.id)
    )).one_or_none()
    # Kept under the address asked for, not the one a Google link led to, so a
    # second tone needs no second trip to Google either.
    wanted = (link or "").strip() or article.url
    if kept and kept.full_text and kept.full_text_url == wanted:
        return kept.full_text
    url = await address_to_read(client, article, link)
    text = await fetch_text(url, transport=transport)
    await session.execute(
        update(Article).where(Article.id == article.id).values(
            full_text=text, full_text_url=wanted[:2048], full_text_at=now or utcnow()
        )
    )
    await session.commit()
    return text


async def prune_text(session: AsyncSession, *, now: datetime | None = None) -> int:
    """Clear article text fetched more than ``KEEP_FOR`` ago. Commits."""
    cutoff = (now or utcnow()) - KEEP_FOR
    result = await session.execute(
        update(Article)
        .where(Article.full_text_at.is_not(None), Article.full_text_at < cutoff)
        .values(full_text=None, full_text_url=None, full_text_at=None)
    )
    await session.commit()
    return result.rowcount or 0
