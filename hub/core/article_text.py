"""An article's own text, read from its page, for a summary to be written from.

A summary written from a headline would be mostly invented, so both summaries -- the curator's
Draft a summary and Compose's "Summarise this link" -- read the article's page first, through
here. Posting and the curator each had a copy of these rules (``services/article_text.py``,
``curator/fulltext.py`` and ``curator/links.py``) until phase 5; each part now binds only its
own wording (``Wording``: the curator's advice names the post's Link box, Compose's does not)
and what it keeps (the curator caches the text on the article; Compose keeps nothing).

- **A Google News link is traded for the article's own address**: older ids carry it in their
  base64, newer ones are exchanged the way Google's page script does it (a signature and
  timestamp from the article page, then ``batchexecute``) -- undocumented, so a failure only
  says to paste the article's own address.
- **Only public addresses are fetched** (``netguard``), every redirect checked before it is
  asked: the text becomes a post, so a link must not reach the home network.
- **Anything less than the whole article is an error starting "Couldn't read full article"**
  (the operator's wording), never a summary of a headline: a refusal (401/402/403/451), a page
  marked not free (JSON-LD ``isAccessibleForFree``) or showing a subscription notice with under
  ``PAYWALL_TRUST`` characters, and under ``MIN_TEXT`` at all. Each summary prompt also asks the
  model whether it was given the whole article, as a backstop.
- **A site that shows its articles only to a browser is read by the PC's Chrome**
  (``pagereader``), only after this app's own request was refused, cut off or came back short
  (``ArticleUnreadable.browser_may_help``) -- never for a 404, a non-HTML page or an address
  that is not public. What comes back goes through the same ``extract`` and ``judge``.

Extraction is the standard library (``html.parser``: JSON-LD ``articleBody``, else the ``<p>``s
of ``<article>``, else all ``<p>``s, never nav/header/footer/aside/figure).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from hub.core import netguard, pagereader

logger = logging.getLogger(__name__)

UNREADABLE = "Couldn't read full article"
#: Sent with every article fetch. Browser-like at the front: some sites answer a bare bot name
#: with a challenge page.
USER_AGENT = "Mozilla/5.0 (compatible; CC-Hub article reader)"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MAX_REDIRECTS = 5
MAX_BYTES = 3_000_000
#: A site refusing the request: a paywall, or a block on anything but a person's browser.
REFUSED = (401, 402, 403, 451)
#: Less text than this is a teaser, a paywall or a page drawn by JavaScript.
MIN_TEXT = 700
#: A page that says it is not free, or shows a subscription notice, is only believed to be
#: whole when it gives at least this much.
PAYWALL_TRUST = 2_500
#: A paragraph shorter than this is a caption, byline or "Advertisement".
MIN_PARAGRAPH = 40
#: How much text is kept and given to the model.
MAX_TEXT = 12_000

GOOGLE_HOST = "news.google.com"
GOOGLE_PAGE = "https://news.google.com/rss/articles/{id}"
GOOGLE_EXCHANGE = "https://news.google.com/_/DotsSplashUi/data/batchexecute"

_PAYWALL_PHRASES = re.compile(
    r"subscribe to (continue|read)|to continue reading|already a subscriber|subscribers only|"
    r"for subscribers|subscription required|sign in to (continue|read)|create a free account to "
    r"(continue|read)|this (article|story|content) is (only )?(available|reserved) (to|for) "
    r"(subscribers|members)|unlock this (article|story)",
    re.IGNORECASE,
)
_SIGNATURE = re.compile(r'data-n-a-sg="([^"]+)"')
_TIMESTAMP = re.compile(r'data-n-a-ts="([^"]+)"')
_EMBEDDED = re.compile(rb"https?://[\x21-\x7e]+")


class ArticleUnreadable(Exception):
    """The article's full text could not be had. The message says why."""

    def __init__(self, reason: str, *, browser_may_help: bool = False) -> None:
        super().__init__(f"{UNREADABLE}: {reason}")
        self.reason = reason
        #: A real browser on the PC might do better: the site refused this app, or sent too
        #: little. Not for an address that is not public, a 404 or a PDF.
        self.browser_may_help = browser_may_help


@dataclass(frozen=True)
class Wording:
    """What each part tells the operator to do next, where the two pages differ."""

    #: After "it is behind a paywall (...)."
    paywall: str
    #: After "only a few lines of it could be read -- ...".
    short: str
    #: Said when nothing else can read it, and the PC was not asked.
    yourself: str


#: Compose's "Summarise this link" (no Link box to paste into).
COMPOSE = Wording(
    paywall="Try a gift link, or write the summary yourself.",
    short="Try another address for it, or write the summary yourself.",
    yourself="Try a gift link, or write the summary yourself.",
)
#: The curator's draft, whose Link box takes another address.
DRAFT = Wording(
    paywall="Paste a gift link into the Link box, or summarise it yourself.",
    short="Paste another address into the Link box, or summarise it yourself.",
    yourself="Paste a gift link into the Link box, or summarise it yourself.",
)


@dataclass
class Page:
    """An article read in full: where it ended up, its text, and what else the page said."""

    url: str
    text: str
    extracted: Extracted

    @property
    def outlet(self) -> str:
        """The outlet's own name (og:site_name, else the JSON-LD publisher), else the host."""
        return self.extracted.site_name or outlet_from_host(self.url)


# --- Google News links -----------------------------------------------------------------


def is_google_news(url: str | None) -> bool:
    parts = urlsplit(url or "")
    return (parts.hostname or "").lower() == GOOGLE_HOST and "/articles/" in parts.path


def google_id(url: str) -> str | None:
    path = urlsplit(url).path
    tail = path.split("/articles/", 1)[1] if "/articles/" in path else ""
    return tail.split("/")[0] or None


def from_id(article_id: str) -> str | None:
    """The address carried in an older id, if this is one."""
    try:
        raw = base64.urlsafe_b64decode(article_id + "=" * (-len(article_id) % 4))
    except (binascii.Error, ValueError):
        return None
    match = _EMBEDDED.search(raw)
    if not match:
        return None
    url = match.group(0).decode("ascii", "ignore")
    return url if not is_google_news(url) and urlsplit(url).hostname else None


async def resolve_google(client: httpx.AsyncClient, url: str, *,
                         user_agent: str = USER_AGENT, timeout=TIMEOUT) -> str | None:
    """The article's own address for a Google News link, or None if Google would not say.
    A link that is not Google's comes back as it is."""
    if not is_google_news(url):
        return url
    article_id = google_id(url)
    if not article_id:
        return None
    embedded = from_id(article_id)
    if embedded:
        return embedded
    try:
        page = await client.get(GOOGLE_PAGE.format(id=article_id), headers={"User-Agent": user_agent},
                                timeout=timeout, follow_redirects=True)
        signature, timestamp = _SIGNATURE.search(page.text), _TIMESTAMP.search(page.text)
        if page.status_code >= 400 or not signature or not timestamp:
            return None
        request = [
            "Fbv4je",
            '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,'
            'null,null,0,1],"X","X",1,[1,1,1],1,1,null,0,0,null,0],'
            f'"{article_id}",{timestamp.group(1)},"{signature.group(1)}"]',
        ]
        answer = await client.post(
            GOOGLE_EXCHANGE, data={"f.req": json.dumps([[request]])}, timeout=timeout,
            headers={"User-Agent": user_agent,
                     "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
        )
        if answer.status_code >= 400:
            return None
        body = json.loads(answer.text.split("\n\n", 1)[1])
        resolved = json.loads(body[0][2])[1]
    except (httpx.HTTPError, ValueError, IndexError, TypeError, KeyError) as exc:
        logger.info("Could not resolve the Google News link %s: %s", url, exc)
        return None
    if isinstance(resolved, str) and resolved.startswith(("http://", "https://")) and not is_google_news(resolved):
        return resolved
    return None


# --- the page's text -------------------------------------------------------------------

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
        self._title: list[str] | None = None
        self.title = ""
        self.site_name = ""
        self.og_title = ""
        self.article_paras: list[str] = []
        self.all_paras: list[str] = []
        self.visible: list[str] = []

    def handle_starttag(self, tag, attrs):
        attr = {k: (v or "") for k, v in attrs}
        if tag == "meta":
            prop = (attr.get("property") or attr.get("name") or "").lower()
            if prop == "og:site_name" and not self.site_name:
                self.site_name = attr.get("content", "").strip()
            elif prop == "og:title" and not self.og_title:
                self.og_title = attr.get("content", "").strip()
            return
        if tag == "title" and not self.title:
            self._title = []
        if tag == "script" and attr.get("type", "").lower() == "application/ld+json":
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
        if tag == "title" and self._title is not None:
            self.title = re.sub(r"\s+", " ", "".join(self._title)).strip()
            self._title = None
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
        if self._title is not None:
            self._title.append(data)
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
        if len(text) >= MIN_PARAGRAPH and text not in self.all_paras:
            self.all_paras.append(text)
            if self._para_in_article:
                self.article_paras.append(text)

    def close(self):
        super().close()
        self._flush()


def _ld_items(value):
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
    paywall_signs: list[str] = field(default_factory=list)
    site_name: str = ""
    title: str = ""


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
    """The article's main text, its outlet and title, and any sign of a paywall."""
    reader = _Reader()
    try:
        reader.feed(html)
        reader.close()
    except Exception as exc:  # html.parser is lenient; this is a last resort
        logger.info("Could not parse the page: %s", exc)
    signs: list[str] = []
    body = ""
    publisher = ""
    for raw in reader.json_ld:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for item in _ld_items(data):
            free = item.get("isAccessibleForFree")
            if (free is False or (isinstance(free, str) and free.strip().lower() == "false")) \
                    and "marked for subscribers" not in signs:
                signs.append("marked for subscribers")
            text = item.get("articleBody")
            if isinstance(text, str) and len(text) > len(body):
                body = re.sub(r"\s+", " ", text).strip()
            owner = item.get("publisher")
            if not publisher and isinstance(owner, dict) and isinstance(owner.get("name"), str):
                publisher = owner["name"].strip()
    paragraphs = "\n\n".join(_without_dangling(reader.article_paras))
    if len(paragraphs) < MIN_TEXT:
        paragraphs = "\n\n".join(_without_dangling(reader.all_paras))
    text = body if len(body) >= len(paragraphs) else paragraphs
    if _PAYWALL_PHRASES.search(" ".join(reader.visible)):
        signs.append("a subscription notice")
    return Extracted(text=text[:MAX_TEXT], paywall_signs=signs,
                     site_name=(reader.site_name or publisher)[:120],
                     title=(reader.og_title or reader.title)[:300])


def judge(extracted: Extracted, wording: Wording) -> str:
    """The text, or ArticleUnreadable when it is not the whole article."""
    text = extracted.text
    if extracted.paywall_signs and len(text) < PAYWALL_TRUST:
        raise ArticleUnreadable(
            f"it is behind a paywall ({' and '.join(extracted.paywall_signs)}). {wording.paywall}"
        )
    if len(text) < MIN_TEXT:
        raise ArticleUnreadable(
            "only a few lines of it could be read -- a paywall, or a page drawn by JavaScript. "
            + wording.short
        )
    return text


def outlet_from_host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


# --- fetching ----------------------------------------------------------------------------


async def read_page(url: str, wording: Wording, *, reader: pagereader.Reader | None = None,
                    transport: httpx.AsyncBaseTransport | None = None) -> Page:
    """The article at ``url`` (not a Google News link: trade that first), fetched here, and when
    the site refuses this app or sends too little, read by the PC's Chrome if ``reader`` is set
    up. Raises ArticleUnreadable."""
    try:
        final, html = await fetch_here(url, transport)
        return _page_from(final, html, wording)
    except ArticleUnreadable as here:
        if not here.browser_may_help or reader is None or not reader.configured:
            if here.browser_may_help and not here.reason.endswith((wording.paywall, wording.short)):
                raise ArticleUnreadable(f"{here.reason} {wording.yourself}") from None
            raise
        failed_here = here.reason
    # The site refused this app or sent too little: the PC's Chrome may be let in.
    try:
        page = await pagereader.read(url, reader, user_agent=USER_AGENT, transport=transport)
    except pagereader.ReaderUnavailable as exc:
        raise ArticleUnreadable(
            f"{_sentence(failed_here, wording)} The PC's page reader was asked too, but {exc} "
            + wording.yourself
        ) from None
    if page.status in REFUSED:
        raise ArticleUnreadable(
            f"the site refused the server and the PC's Chrome too (HTTP {page.status}). If it "
            "is a subscription, log in to it in the reader's Chrome (python -m pagereader "
            "login on the PC). " + wording.yourself
        )
    try:
        return _page_from(page.url, page.html, wording)
    except ArticleUnreadable as there:
        raise ArticleUnreadable(f"read through the PC's Chrome, {there.reason}") from None


def _sentence(reason: str, wording: Wording) -> str:
    """A reason as a sentence of its own, without the advice it ends with."""
    for advice in (wording.paywall, wording.short):
        if reason.endswith(advice):
            reason = reason[: -len(advice)]
    reason = reason.strip()
    return reason[:1].upper() + reason[1:].rstrip(".") + "."


def _page_from(url: str, html: str, wording: Wording) -> Page:
    extracted = extract(html)
    try:
        text = judge(extracted, wording)
    except ArticleUnreadable as short:
        short.browser_may_help = True
        raise
    return Page(url=url, text=text, extracted=extracted)


@asynccontextmanager
async def get_public(client: httpx.AsyncClient, url: str):
    """A streamed GET, every redirect checked by ``netguard`` before it is asked. Yields the
    response and where it ended up. Raises ArticleUnreadable."""
    for _ in range(MAX_REDIRECTS + 1):
        refused = await netguard.why_not_public(url)
        if refused:
            raise ArticleUnreadable(refused)
        async with client.stream("GET", url) as response:
            if not response.is_redirect:
                yield response, url
                return
            url = urljoin(url, response.headers.get("location", ""))
    raise ArticleUnreadable("the page redirected too many times.")


async def fetch_here(url: str, transport: httpx.AsyncBaseTransport | None = None) -> tuple[str, str]:
    """The page at ``url`` as this app fetches it, and where it ended up. Raises
    ArticleUnreadable."""
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT, follow_redirects=False, transport=transport,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        ) as client, get_public(client, url) as (response, final):
            return final, await _body(response)
    except httpx.TimeoutException as exc:
        raise ArticleUnreadable("the site did not answer in time.", browser_may_help=True) from exc
    except httpx.HTTPError as exc:
        # Some blocks cut the connection rather than answer.
        raise ArticleUnreadable(f"the page could not be fetched ({exc.__class__.__name__}).",
                                browser_may_help=True) from exc


async def _body(response: httpx.Response) -> str:
    status = response.status_code
    if status in REFUSED:
        raise ArticleUnreadable(
            f"the site refused (HTTP {status}) -- a paywall, or a block on automated reading.",
            browser_may_help=True,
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
    return raw.decode(response.charset_encoding or "utf-8", errors="replace")
