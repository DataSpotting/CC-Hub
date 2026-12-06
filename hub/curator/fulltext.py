"""The article's own text, read from its page, for a summary to be written from.

A Google News search gives little more than a headline, so a summary written
from what collection stored would be mostly invented. When a summary is drafted
the article's page is fetched -- from the address the operator pasted into the
post's Link box, else the article's, with a Google News link first traded for
the article's own (``curator.links``) -- and its main text pulled out with the
standard library (nothing for the Windows install to compile).

**Anything that cannot be read in full is an error, never a summary of a
headline**: ``ArticleUnreadable``, whose message starts "Couldn't read full
article" (the operator's wording). A refusal (401/402/403/451), a page marked
not free (JSON-LD ``isAccessibleForFree``) or showing a subscription notice with
little text, and a page with too little text at all are all caught here; the
summary prompt also asks the model whether what it was given is the whole
article, as a backstop.

**Only public addresses are fetched.** The address comes from a news feed, a
search result or a paste, and the text becomes a public post: without the check
a link could point the curator at the router or another container on the home
server and have the answer summarised. Redirects are followed by hand so every
hop is checked, as the posting app does for Bluesky's link cards.

The text is kept on the article (``Article.full_text``) so trying another tone
or model does not fetch the page again, and cleared a few hours later
(``prune_text``): only a drafting session needs it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator import links, pcreader
from hub.curator.collectors.base import USER_AGENT
from hub.curator.config import CuratorSettings, get_settings
from hub.curator.models import Article
from hub.curator.timeutils import utcnow

logger = logging.getLogger(__name__)

UNREADABLE = "Couldn't read full article"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MAX_REDIRECTS = 5
MAX_BYTES = 3_000_000
#: Less text than this is a teaser, a paywall or a page drawn by JavaScript.
MIN_TEXT = 700
#: A site refusing the request: a paywall, or a block on anything but a person's browser.
REFUSED = (401, 402, 403, 451)
#: A page that says it is not free, or shows a subscription notice, is only
#: believed to be whole when it gives at least this much.
PAYWALL_TRUST = 2_500
#: A paragraph shorter than this is a caption, byline or "Advertisement".
MIN_PARAGRAPH = 40
#: How much text is kept and given to the model.
MAX_TEXT = 12_000
#: Text fetched longer ago than this is cleared by each prune; younger text is
#: left for a drafting session that may still be going.
KEEP_FOR = timedelta(hours=1)
#: The prune runs this often, on a fixed schedule and from every cycle when the
#: last one is this old (``jobs.prune_text_if_due``).
PRUNE_EVERY = timedelta(hours=6)
LAST_PRUNE_KEY = "last_text_prune"

_PAYWALL_PHRASES = re.compile(
    r"subscribe to (continue|read)|to continue reading|already a subscriber|subscribers only|"
    r"for subscribers|subscription required|sign in to (continue|read)|create a free account to "
    r"(continue|read)|this (article|story|content) is (only )?(available|reserved) (to|for) "
    r"(subscribers|members)|unlock this (article|story)",
    re.IGNORECASE,
)


class ArticleUnreadable(Exception):
    """The article's full text could not be had. The message says why."""

    def __init__(self, reason: str, *, browser_may_help: bool = False) -> None:
        super().__init__(f"{UNREADABLE}: {reason}")
        self.reason = reason
        #: A real browser on the PC might do better: the site refused this app, or
        #: sent too little. Not for an address that is not public, a 404 or a PDF.
        self.browser_may_help = browser_may_help


# --- extracting the text --------------------------------------------------------

#: Text inside these is never the article.
_SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "figure",
         "figcaption", "button", "svg", "template", "iframe", "select", "label"}


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.in_article = 0
        self.json_ld: list[str] = []
        self._ld: list[str] | None = None
        self._para: list[str] | None = None
        self._para_in_article = False
        self.article_paras: list[str] = []
        self.all_paras: list[str] = []
        self.visible: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and any(k == "type" and (v or "").lower() == "application/ld+json" for k, v in attrs):
            self._ld = []
        if tag in _SKIP:
            self.skip += 1
            return
        if tag == "article":
            self.in_article += 1
        if tag == "p":
            self._flush()
            self._para = []
            self._para_in_article = self.in_article > 0
        elif tag == "br" and self._para is not None:
            self._para.append(" ")

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.json_ld.append("".join(self._ld))
            self._ld = None
        if tag in _SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if tag == "p":
            self._flush()
        elif tag == "article":
            self._flush()
            self.in_article = max(0, self.in_article - 1)

    def handle_data(self, data):
        if self._ld is not None:
            self._ld.append(data)
            return
        if self.skip:
            return
        self.visible.append(data)
        if self._para is not None:
            self._para.append(data)

    def _flush(self) -> None:
        if self._para is None:
            return
        text = re.sub(r"\s+", " ", "".join(self._para)).strip()
        self._para = None
        if len(text) < MIN_PARAGRAPH:
            return
        if text not in self.all_paras:
            self.all_paras.append(text)
            if self._para_in_article:
                self.article_paras.append(text)

    def close(self):
        super().close()
        self._flush()


def _ld_items(value):
    """Every dict in a JSON-LD block, however nested (lists, @graph, hasPart)."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _ld_items(child)
    elif isinstance(value, list):
        for child in value:
            yield from _ld_items(child)


@dataclass
class Extracted:
    text: str
    #: The page says it is for subscribers (JSON-LD or a notice in the text).
    paywall_signs: list[str] = field(default_factory=list)


#: A paragraph up to the end of its last sentence, before a closing one that
#: ends on a colon.
_BEFORE_POINTER = re.compile(r"(.*[.!?][\"\u201d\u2019)]?)\s+[^.!?]*:$", re.DOTALL)


def _without_dangling(paragraphs: list[str]) -> list[str]:
    """Without closing lines that only point at what follows ("To learn more,
    visit:"): the link or list after them is not kept, and an article ending on a
    colon looked cut off -- to the model too, which then called it incomplete."""
    kept = list(paragraphs)
    while kept and kept[-1].rstrip().endswith(":"):
        # Only the pointing sentence goes: on NASA's pages it closes a long
        # paragraph of the article's own text.
        earlier = _BEFORE_POINTER.match(kept.pop().rstrip())
        if earlier:
            kept.append(earlier.group(1))
            break
    return kept


def extract(html: str) -> Extracted:
    """The article's main text and any sign that it is behind a paywall."""
    reader = _Reader()
    try:
        reader.feed(html)
        reader.close()
    except Exception as exc:  # html.parser is lenient; this is a last resort
        logger.info("Could not parse the page: %s", exc)
    signs: list[str] = []
    body = ""
    for raw in reader.json_ld:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for item in _ld_items(data):
            free = item.get("isAccessibleForFree")
            if free is False or (isinstance(free, str) and free.strip().lower() == "false"):
                if "marked for subscribers" not in signs:
                    signs.append("marked for subscribers")
            text = item.get("articleBody")
            if isinstance(text, str) and len(text) > len(body):
                body = re.sub(r"\s+", " ", text).strip()
    paragraphs = "\n\n".join(_without_dangling(reader.article_paras))
    if len(paragraphs) < MIN_TEXT:
        paragraphs = "\n\n".join(_without_dangling(reader.all_paras))
    text = body if len(body) >= len(paragraphs) else paragraphs
    if _PAYWALL_PHRASES.search(" ".join(reader.visible)):
        signs.append("a subscription notice")
    return Extracted(text=text[:MAX_TEXT], paywall_signs=signs)


def judge(extracted: Extracted) -> str:
    """The text, or ArticleUnreadable when it is not the whole article."""
    text = extracted.text
    if extracted.paywall_signs and len(text) < PAYWALL_TRUST:
        raise ArticleUnreadable(
            f"it is behind a paywall ({' and '.join(extracted.paywall_signs)}). Paste a gift "
            "link into the Link box, or summarise it yourself."
        )
    if len(text) < MIN_TEXT:
        raise ArticleUnreadable(
            "only a few lines of it could be read -- a paywall, or a page drawn by JavaScript. "
            "Paste another address into the Link box, or summarise it yourself."
        )
    return text


# --- fetching ------------------------------------------------------------------


async def resolve_addresses(host: str) -> list[str]:
    """Every address ``host`` resolves to. A function so tests can swap it."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def why_not_public(url: str) -> str | None:
    """Why ``url`` may not be fetched, or None: http(s) on the usual ports, to a
    host whose every address is public. A name that cannot be looked up is said
    as such -- reported as "not public", a DNS fault on the server read as a
    refusal of the address."""
    parts = urlsplit(url)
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


@asynccontextmanager
async def _get_public(client: httpx.AsyncClient, url: str):
    """A streamed GET, every redirect checked by ``why_not_public`` before it is asked."""
    for _ in range(MAX_REDIRECTS + 1):
        refused = await why_not_public(url)
        if refused:
            raise ArticleUnreadable(refused)
        async with client.stream("GET", url) as response:
            if not response.is_redirect:
                yield response
                return
            url = urljoin(url, response.headers.get("location", ""))
    raise ArticleUnreadable("the page redirected too many times.")


#: What to do when nothing else can read it; said only where the PC was not asked.
YOURSELF = " Paste a gift link into the Link box, or summarise it yourself."


async def fetch_text(url: str, *, transport: httpx.AsyncBaseTransport | None = None,
                     settings: CuratorSettings | None = None) -> str:
    """The article's main text at ``url``: fetched here, and when the site refuses
    this app or sends too little, read by the PC's Chrome (``curator.pcreader``)
    if one is set up. Raises ArticleUnreadable."""
    try:
        return await _fetch_here(url, transport)
    except ArticleUnreadable as here:
        settings = settings or get_settings()
        if not here.browser_may_help or not pcreader.configured(settings):
            if here.browser_may_help and not here.reason.endswith("yourself."):
                raise ArticleUnreadable(here.reason + YOURSELF) from None
            raise
        failed_here = here.reason
    try:
        page = await pcreader.read(url, settings, transport=transport)
    except pcreader.ReaderUnavailable as exc:
        raise ArticleUnreadable(
            f"{_sentence(failed_here)} The PC's page reader was asked too, but {exc}" + YOURSELF
        ) from None
    if page.status in REFUSED:
        raise ArticleUnreadable(
            f"the site refused the server and the PC's Chrome too (HTTP {page.status}). If it "
            "is a subscription, log in to it in the reader's Chrome (python -m pagereader "
            "login on the PC)." + YOURSELF
        )
    try:
        return judge(extract(page.html))
    except ArticleUnreadable as there:
        raise ArticleUnreadable(f"read through the PC's Chrome, {there.reason}") from None


def _sentence(reason: str) -> str:
    """A reason as a sentence of its own, without the advice it ends with here."""
    reason = reason.split(" Paste ")[0].strip()
    return reason[:1].upper() + reason[1:].rstrip(".") + "."


async def _fetch_here(url: str, transport: httpx.AsyncBaseTransport | None) -> str:
    """The article's main text, fetched by this app itself. Raises ArticleUnreadable."""
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT, follow_redirects=False, transport=transport,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        ) as client, _get_public(client, url) as response:
            status = response.status_code
            if status in REFUSED:
                raise ArticleUnreadable(
                    f"the site refused (HTTP {status}) -- a paywall, or a block on automated "
                    "reading.", browser_may_help=True,
                )
            if status == 404:
                raise ArticleUnreadable("the page was not found (HTTP 404).")
            if status >= 400:
                raise ArticleUnreadable(f"the site answered HTTP {status}.",
                                        browser_may_help=status in (429, 503))
            kind = response.headers.get("content-type", "").lower()
            if kind and "html" not in kind:
                raise ArticleUnreadable(f"it is not a web page ({kind.split(';')[0]}).")
            raw = b""
            async for chunk in response.aiter_bytes():
                raw += chunk
                if len(raw) > MAX_BYTES:
                    break
            html = raw.decode(response.charset_encoding or "utf-8", errors="replace")
    except httpx.TimeoutException as exc:
        raise ArticleUnreadable("the site did not answer in time.", browser_may_help=True) from exc
    except httpx.HTTPError as exc:
        # Some blocks cut the connection rather than answer.
        raise ArticleUnreadable(f"the page could not be fetched ({exc.__class__.__name__}).",
                                browser_may_help=True) from exc
    try:
        return judge(extract(html))
    except ArticleUnreadable as short:
        short.browser_may_help = True
        raise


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
