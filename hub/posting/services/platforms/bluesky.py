"""Bluesky adapter (AT Protocol).

Credentials are a handle plus an **app password** (Settings -> Privacy and
Security -> App Passwords on bsky.app), never the account password.

At this volume -- a handful of posts a day -- a fresh login per post is
cheaper in complexity than caching and refreshing session strings.
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import re
import socket
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from hub.posting.services.platforms.base import (
    MAX_COMMENTS,
    SENT_THEN_LOST,
    CredentialsMissing,
    Metrics,
    PlatformAdapter,
    PlatformError,
    PlatformField,
    PostContent,
    PostGone,
    PostResult,
    RemoteComment,
    RemotePost,
    VerifyResult,
    maybe_published,
)
from hub.posting.services.platforms.metrics_http import (
    MAX_PAGES,
    as_int,
    http_error,
    network_error,
    parse_time,
)

logger = logging.getLogger(__name__)

# Bluesky caps blobs at 1,000,000 bytes. Leave headroom for the encoder.
MAX_BLOB_BYTES = 950_000
#: Bluesky's second limit on a post's text, beside 300 graphemes: the record
#: holds at most 3000 bytes of UTF-8.
MAX_TEXT_BYTES = 3000
MAX_IMAGES = 4

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
#: A link's label is at most this many characters, ending in "…" if cut.
LINK_LABEL_MAX = 30


def short_label(url: str) -> str:
    """How a link reads in a Bluesky post: no scheme, no "www.", and cut to
    ``LINK_LABEL_MAX`` -- "nytimes.com/2026/10/05/busin…" -- so the post reads
    cleanly and a long address does not eat the 300 characters. Trailing
    sentence punctuation is not part of the link."""
    core = url.rstrip(".,;:!?")
    tail = url[len(core):]
    label = re.sub(r"^https?://(www\.)?", "", core, flags=re.IGNORECASE).rstrip("/")
    if len(label) > LINK_LABEL_MAX:
        label = label[: LINK_LABEL_MAX - 1] + "…"
    return label + tail


#: Not preceded by a word character, so "foo#bar" is not a tag -- matches
#: Bluesky's own reading of where a hashtag starts.
_TAG_RE = re.compile(r"(?<!\w)#(\w+)")

#: XRPC error names that mean the credentials are the problem, not the content.
#: A fresh login happens per post, so none of these get better on a retry.
AUTH_ERROR_NAMES = frozenset(
    {
        "AuthenticationRequired",
        "AuthFactorTokenRequired",
        "AccountTakedown",
        "ExpiredToken",
        "InvalidToken",
    }
)


#: Bluesky's own link-preview service -- what the app calls when a link is
#: pasted. Its servers never fetch a page for a post; the card is data the
#: poster attaches, so an API post has to look it up the same way.
CARD_SERVICE = "https://cardyb.bsky.app/v1/extract"
CARD_TIMEOUT = 10.0
MAX_PAGE_BYTES = 512 * 1024
#: Redirects followed when fetching a page or a card image, each one checked.
MAX_CARD_REDIRECTS = 5


@dataclass
class LinkCard:
    title: str
    description: str = ""
    image_url: str | None = None


class _OpenGraph(HTMLParser):
    """og:title / og:description / og:image, and <title> as a fallback."""

    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag, attrs):
        values = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            if key in ("og:title", "og:description", "og:image", "description",
                       "twitter:image") and key not in self.meta:
                self.meta[key] = values.get("content", "").strip()
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def _web(url: str | None) -> bool:
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


async def resolve_addresses(host: str) -> list[str]:
    """Every address ``host`` resolves to. A function so tests can swap it."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def _public(url: str) -> bool:
    """Whether ``url`` is http(s) on the usual ports, to a host whose every
    address is on the public internet.

    The page and its og:image are whatever a news story links to, and the
    image is uploaded to Bluesky for anyone to see -- so without this a page
    could point the app at the router, the home network or another container
    and have the answer posted. Every address must be public, or a host that
    also resolves to 192.168.x.x would pass.
    """
    if not _web(url):
        return False
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    try:
        addresses = await resolve_addresses(parts.hostname)
        return bool(addresses) and all(
            ipaddress.ip_address(address.split("%")[0]).is_global for address in addresses
        )
    except (OSError, UnicodeError, ValueError):
        return False


@asynccontextmanager
async def _get_public(client: httpx.AsyncClient, url: str):
    """A streamed GET of ``url``, following redirects by hand so that every hop
    is checked by ``_public`` before it is requested. Yields None for an
    address that is refused, or too many redirects."""
    for _ in range(MAX_CARD_REDIRECTS + 1):
        if not await _public(url):
            logger.info("Not fetching %s for a link card: not a public web address", url)
            yield None
            return
        async with client.stream("GET", url) as response:
            if not response.is_redirect:
                yield response
                return
            url = urljoin(url, response.headers.get("location", ""))
    logger.info("Not fetching %s for a link card: too many redirects", url)
    yield None


async def _limited(response: httpx.Response, limit: int) -> bytes | None:
    body = b""
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > limit:
            return None
    return body


async def fetch_link_card(
    link: str, title: str | None, transport: httpx.AsyncBaseTransport | None = None
) -> LinkCard:
    """What a card for ``link`` shows. Never raises: a card always goes out.

    Bluesky's preview service first, then the page's own Open Graph tags,
    then just the title we were given.
    """
    fallback = LinkCard(title=(title or "").strip() or link)
    async with httpx.AsyncClient(
        # Redirects are followed by _get_public, which checks each one.
        timeout=CARD_TIMEOUT, follow_redirects=False, transport=transport,
        headers={"User-Agent": "Mozilla/5.0 (compatible; social-posting link preview)"},
    ) as client:
        try:
            response = await client.get(CARD_SERVICE, params={"url": link})
            data = response.json() if response.status_code == 200 else {}
            if isinstance(data, dict) and not data.get("error") and (
                data.get("title") or data.get("image")
            ):
                return LinkCard(
                    title=(title or "").strip() or str(data.get("title") or "") or link,
                    description=str(data.get("description") or ""),
                    image_url=data.get("image") if _web(data.get("image")) else None,
                )
        except Exception as exc:
            # Not only HTTPError: httpx.InvalidURL is a plain Exception, and a
            # card never fails a post whatever the preview service sends.
            logger.info("Bluesky preview service failed for %s: %s", link, exc)

        try:
            async with _get_public(client, link) as response:
                ok = response is not None and response.status_code == 200
                page = await _limited(response, MAX_PAGE_BYTES) if ok else None
        except Exception as exc:  # see above: InvalidURL is not an HTTPError
            logger.info("Could not fetch %s for its card: %s", link, exc)
            page = None
    if not page:
        return fallback

    parser = _OpenGraph()
    try:
        parser.feed(page.decode("utf-8", errors="replace"))
    except Exception:
        # Whatever a malformed page does to the parser, the post still goes.
        return fallback
    image = parser.meta.get("og:image") or parser.meta.get("twitter:image")
    image = urljoin(link, image) if image else None
    return LinkCard(
        title=fallback.title if title else (parser.meta.get("og:title") or parser.title.strip() or link),
        description=parser.meta.get("og:description") or parser.meta.get("description") or "",
        image_url=image if _web(image) else None,
    )


async def fetch_thumbnail(
    url: str, transport: httpx.AsyncBaseTransport | None = None
) -> bytes | None:
    """The card's image, if it is an image under Bluesky's blob limit."""
    try:
        async with httpx.AsyncClient(
            timeout=CARD_TIMEOUT, follow_redirects=False, transport=transport
        ) as client, _get_public(client, url) as response:
            if response is None:
                return None
            kind = response.headers.get("content-type", "")
            if response.status_code != 200 or not kind.startswith("image/"):
                return None
            return await _limited(response, MAX_BLOB_BYTES)
    except Exception as exc:
        # An og:image is whatever someone else's page says: a newline in it, a
        # port that is not a number. httpx.InvalidURL is not an HTTPError.
        logger.info("Could not fetch the card image %s: %s", url, exc)
        return None


def count_graphemes(text: str) -> int:
    """Approximate grapheme count, which is how Bluesky counts its 300 limit.

    ``len()`` counts code points, so a family emoji reads as 7 characters and a
    flag as 2. This collapses combining marks, ZWJ sequences, variation
    selectors and regional-indicator pairs, which covers the cases that show up
    in practice without pulling in a Unicode segmentation dependency.
    """
    count = 0
    index = 0
    length = len(text)

    while index < length:
        char = text[index]
        index += 1

        # Regional indicators pair up into one flag.
        if "\U0001F1E6" <= char <= "\U0001F1FF":
            if index < length and "\U0001F1E6" <= text[index] <= "\U0001F1FF":
                index += 1
            count += 1
            continue

        # Absorb combining marks, variation selectors, skin-tone modifiers,
        # keycaps, and anything joined on with a ZWJ.
        while index < length:
            nxt = text[index]
            if (
                unicodedata.combining(nxt)
                or nxt in "\uFE0E\uFE0F\u20E3"
                or "\U0001F3FB" <= nxt <= "\U0001F3FF"
            ):
                index += 1
            elif nxt == "\u200D" and index + 1 < length:
                index += 2  # ZWJ plus whatever it joins
            else:
                break

        count += 1

    return count


async def _close_client(client) -> None:
    """atproto's AsyncClient holds an httpx client of its own."""
    request = getattr(client, "request", None)
    try:
        if request is not None and hasattr(request, "close"):
            await request.close()
    except Exception:  # closing must never fail a post
        logger.debug("Could not close a Bluesky client", exc_info=True)


class BlueskyAdapter(PlatformAdapter):
    name = "bluesky"
    display_name = "Bluesky"
    max_text_length = 300
    supports_images = True
    max_images = MAX_IMAGES
    requires_headline = False
    # The link goes in a preview card (no characters); with photos, which a
    # post cannot carry alongside a card, in the first reply.
    supports_link_card = True
    supports_link_comment = True
    supports_threads = True
    #: Tests point the card lookups at a mock transport.
    card_transport: httpx.AsyncBaseTransport | None = None

    credential_fields = (
        PlatformField(
            key="handle",
            label="Handle",
            secret=False,
            placeholder="you.bsky.social",
            help_text="Your full handle, without the @.",
        ),
        PlatformField(
            key="app_password",
            label="App password",
            secret=True,
            placeholder="xxxx-xxxx-xxxx-xxxx",
            help_text=(
                "Create one under Settings -> Privacy and Security -> App "
                "Passwords. Do not use your account password."
            ),
        ),
        PlatformField(
            key="service_url",
            label="Service URL",
            secret=False,
            required=False,
            placeholder="https://bsky.social",
            help_text="Only change this for a self-hosted PDS.",
        ),
    )

    notes = (
        "300 characters. Up to 4 images. A post's link goes in a preview card, "
        "costing no characters -- or, with photos, in the first reply. "
        "#hashtags are made searchable automatically."
    )

    def text_length(self, text: str) -> int:
        # A link is shown -- and so counted -- as its short label.
        return count_graphemes(_URL_RE.sub(lambda m: short_label(m.group(0)), text))

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        super().validate(content, options)
        if len(content.image_paths) > MAX_IMAGES:
            raise PlatformError(
                f"Bluesky accepts at most {MAX_IMAGES} images; "
                f"this post has {len(content.image_paths)}.",
                invalid_content=True,
            )
        shown = _URL_RE.sub(lambda m: short_label(m.group(0)), content.text or "")
        if len(shown.encode("utf-8")) > MAX_TEXT_BYTES:
            # Emoji-heavy text can be inside 300 graphemes and still over this.
            raise PlatformError(
                f"Bluesky caps a post at {MAX_TEXT_BYTES} bytes as well as 300 "
                "characters, and this one is over it -- shorten it or use fewer emoji.",
                invalid_content=True,
            )

    # --- Internals ---

    @staticmethod
    def _classify(exc: Exception, doing: str) -> PlatformError:
        """Turn an atproto exception into a PlatformError with the right flags.

        Read off the HTTP status and the XRPC error name, never matched against
        the exception's text: ``str()`` on a RequestErrorBase is the repr of the
        whole Response object, so substring tests on it match whatever happens
        to appear in a header or payload -- and it is empty for a timeout,
        which has no response at all.

        The flags decide whether posting_service retries, so the two directions
        matter equally: a rate limit is the case the backoff exists for, and a
        record the server has rejected will be rejected identically three more
        times.
        """
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        content = getattr(response, "content", None)
        name = getattr(content, "error", None)
        detail = getattr(content, "message", None)

        summary = " -- ".join(p for p in (name, detail) if p)
        if not summary:
            summary = str(exc) or type(exc).__name__
        message = f"{doing}: {summary}"
        if status is not None:
            message += f" (HTTP {status})"

        payload = {"status": status, "error": name, "message": detail}

        if status == 429 or name == "RateLimitExceeded":
            return PlatformError(
                message,
                http_status=status,
                retryable=True,
                rate_limited=True,
                response=payload,
            )

        if status in (401, 403) or name in AUTH_ERROR_NAMES:
            return PlatformError(
                f"{message}. Check the handle and app password in Settings.",
                http_status=status,
                retryable=False,
                response=payload,
            )

        if status is not None and 400 <= status < 500:
            # The server has judged the content itself; sending it again
            # unchanged only burns the retry budget.
            return PlatformError(
                message,
                http_status=status,
                retryable=False,
                invalid_content=True,
                response=payload,
            )

        # A 5xx, a timeout, or a network error with no response at all. The
        # post is fine -- the far end is not -- so let the backoff have it.
        return PlatformError(
            message, http_status=status, retryable=True, response=payload
        )

    def _service_url(self) -> str:
        return (self.credentials.get("service_url") or "https://bsky.social").rstrip("/")

    async def _client(self):
        """Log in once and return the authenticated client.

        Kept on the adapter, so a post, every reply of its thread and its link
        comment share one session: logging in for each of them could run into
        Bluesky's limit on new sessions part-way through a long thread.
        """
        session = getattr(self, "_session", None)
        if session is not None:
            return session

        from atproto import AsyncClient
        from atproto_client.exceptions import AtProtocolError

        handle = self.credentials.get("handle")
        app_password = self.credentials.get("app_password")
        if not handle or not app_password:
            raise CredentialsMissing("Bluesky")

        client = AsyncClient(base_url=self._service_url())
        try:
            profile = await client.login(handle, app_password)
        except AtProtocolError as exc:
            await _close_client(client)
            raise self._classify(exc, "Bluesky login failed") from exc
        self._session = (client, profile)
        return self._session

    async def close(self) -> None:
        session = getattr(self, "_session", None)
        self._session = None
        if session is not None:
            await _close_client(session[0])

    def _send_failed(self, exc: Exception, action: str, rejected: str) -> PlatformError:
        """A failed send_post: was the record sent before the answer was lost?

        atproto keeps the httpx error as the cause of a transport failure, so
        a connection that never opened (retryable) can be told from a request
        that reached the server and then timed out (it may have posted; see
        ``maybe_published``). RemoteProtocolError is not mapped by atproto at
        all and arrives as itself.
        """
        cause = exc if isinstance(exc, httpx.HTTPError) else exc.__cause__
        if getattr(exc, "response", None) is None and isinstance(cause, SENT_THEN_LOST):
            return maybe_published(self.display_name, action, type(cause).__name__)
        if isinstance(exc, httpx.HTTPError):
            return PlatformError(f"{rejected}: {exc}", retryable=True, response=str(exc))
        return self._classify(exc, rejected)

    def _build_text(self, content: PostContent):
        """Return text for the API, with link and hashtag facets.

        Without a facet a URL posts as plain text and is not clickable, and a
        "#word" is just four characters -- Bluesky only treats it as a real,
        searchable hashtag when a tag facet is attached to that span.
        """
        from atproto import client_utils

        text = content.text or ""
        if content.link and content.link not in text:
            text = f"{text}\n\n{content.link}".strip()

        # Merged and sorted by position so the two kinds interleave correctly
        # in one left-to-right pass.
        spans = sorted(
            [(m.start(), m.end(), "link", m) for m in _URL_RE.finditer(text)]
            + [(m.start(), m.end(), "tag", m) for m in _TAG_RE.finditer(text)],
            key=lambda span: span[0],
        )
        if not spans:
            return text

        builder = client_utils.TextBuilder()
        cursor = 0
        for start, end, kind, match in spans:
            if start < cursor:
                # A "#" inside a URL's own fragment (.../page#section) also
                # matches _TAG_RE; the URL, which starts earlier, already
                # claimed this span, so skip the nested false match.
                continue
            if start > cursor:
                builder.text(text[cursor:start])

            if kind == "link":
                url = match.group(0)
                # Trailing punctuation is almost always sentence punctuation,
                # not part of the link.
                trailing = ""
                while url and url[-1] in ".,;:!?":
                    trailing = url[-1] + trailing
                    url = url[:-1]
                # Shown as a short label, as Bluesky's own app does with a
                # pasted link; the facet still opens the whole address.
                builder.link(short_label(url), url)
                if trailing:
                    builder.text(trailing)
            else:
                builder.tag(match.group(0), match.group(1))

            cursor = end

        if cursor < len(text):
            builder.text(text[cursor:])

        return builder

    def _read_image(self, path: Path) -> bytes:
        """Read an image, recompressing if it exceeds the blob limit.

        Synchronous on purpose -- it is called through asyncio.to_thread, the
        way image_service runs its render. Reading a file and having Pillow
        re-encode it is not something to do on the event loop of the one
        worker that also holds the scheduler.
        """
        data = path.read_bytes()
        if len(data) <= MAX_BLOB_BYTES:
            return data

        from PIL import Image

        logger.info(
            "Image %s is %d bytes, over the Bluesky blob limit; recompressing.",
            path.name,
            len(data),
        )

        try:
            with Image.open(path) as img:
                img = img.convert("RGB")
                # Step quality down, then dimensions, until it fits.
                for quality in (85, 75, 65, 55):
                    buffer = io.BytesIO()
                    img.save(buffer, format="JPEG", quality=quality, optimize=True)
                    if buffer.tell() <= MAX_BLOB_BYTES:
                        return buffer.getvalue()

                scaled = img
                for _ in range(4):
                    scaled = scaled.resize(
                        (max(1, scaled.width // 2), max(1, scaled.height // 2)),
                        Image.Resampling.LANCZOS,
                    )
                    buffer = io.BytesIO()
                    scaled.save(buffer, format="JPEG", quality=75, optimize=True)
                    if buffer.tell() <= MAX_BLOB_BYTES:
                        return buffer.getvalue()
        except OSError as exc:
            raise PlatformError(
                f"Could not read or recompress {path.name}: {exc}",
                invalid_content=True,
            ) from exc

        raise PlatformError(
            f"{path.name} is too large for Bluesky even after recompression.",
            invalid_content=True,
        )

    async def _images_embed(self, client, paths: list[Path], alt: str | None):
        """Upload ``paths`` and return the images embed that names them."""
        from atproto import models
        from atproto_client.exceptions import AtProtocolError

        images = []
        for path in paths:
            blob_data = await asyncio.to_thread(self._read_image, Path(path))
            try:
                upload = await client.upload_blob(blob_data)
            except AtProtocolError as exc:
                raise self._classify(exc, "Bluesky rejected the image upload") from exc
            images.append(models.AppBskyEmbedImages.Image(alt=alt or "", image=upload.blob))
        return models.AppBskyEmbedImages.Main(images=images)

    async def _card_embed(self, client, content: PostContent):
        """The external embed for ``content.card_link``.

        A card that cannot get its image still goes out with its title: the
        post must never fail over a preview.
        """
        from atproto import models
        from atproto_client.exceptions import AtProtocolError

        card = await fetch_link_card(content.card_link, content.headline, self.card_transport)
        thumb = None
        if card.image_url:
            data = await fetch_thumbnail(card.image_url, self.card_transport)
            if data:
                try:
                    thumb = (await client.upload_blob(data)).blob
                except (AtProtocolError, httpx.HTTPError) as exc:
                    logger.info("Bluesky refused the card image: %s", exc)
        return models.AppBskyEmbedExternal.Main(
            external=models.AppBskyEmbedExternal.External(
                uri=content.card_link,
                title=card.title[:300],
                description=card.description[:1000],
                thumb=thumb,
            )
        )

    # --- Interface ---

    async def add_link_comment(self, result: PostResult, link: str) -> str | None:
        """Reply to the post with its link -- used when photos took the embed."""
        from atproto import models
        from atproto_client.exceptions import AtProtocolError

        response = result.response or {}
        uri, cid = response.get("uri"), response.get("cid")
        if not uri or not cid:
            raise PlatformError("Bluesky: the post's id was not recorded, so it cannot be replied to.")
        client, _profile = await self._client()
        parent = models.ComAtprotoRepoStrongRef.Main(uri=uri, cid=cid)
        try:
            reply = await client.send_post(
                text=self._build_text(PostContent(text=link)),
                reply_to=models.AppBskyFeedPost.ReplyRef(parent=parent, root=parent),
                langs=["en"],
            )
        except (AtProtocolError, httpx.HTTPError) as exc:
            raise self._send_failed(exc, "link reply", "Bluesky rejected the link reply") from exc
        return getattr(reply, "uri", None)

    async def post_reply(
        self,
        root: PostResult,
        parent: PostResult,
        text: str,
        options: dict[str, Any] | None = None,
        images: list[Path] | None = None,
    ) -> PostResult:
        """A reply in a thread: ``parent`` is the post above, ``root`` the first."""
        from atproto import models
        from atproto_client.exceptions import AtProtocolError

        refs = []
        for result in (root, parent):
            response = result.response or {}
            if not response.get("uri") or not response.get("cid"):
                raise PlatformError("Bluesky: a post in this thread has no recorded id to reply to.")
            refs.append(models.ComAtprotoRepoStrongRef.Main(uri=response["uri"], cid=response["cid"]))
        client, profile = await self._client()
        embed = await self._images_embed(client, images, None) if images else None
        try:
            reply = await client.send_post(
                text=self._build_text(PostContent(text=text)),
                embed=embed,
                reply_to=models.AppBskyFeedPost.ReplyRef(root=refs[0], parent=refs[1]),
                langs=["en"],
            )
        except (AtProtocolError, httpx.HTTPError) as exc:
            raise self._send_failed(exc, "thread reply", "Bluesky rejected a reply in the thread") from exc
        uri = getattr(reply, "uri", None)
        handle = getattr(profile, "handle", None) or self.credentials.get("handle")
        url = f"https://bsky.app/profile/{handle}/post/{uri.rsplit('/', 1)[-1]}" if uri and handle else None
        return PostResult(
            external_id=uri, url=url, http_status=200,
            response={"uri": uri, "cid": getattr(reply, "cid", None)},
        )

    async def verify(self) -> VerifyResult:
        try:
            _client_unused, profile = await self._client()
            await self.close()
        except CredentialsMissing as exc:
            return VerifyResult(ok=False, detail=str(exc))
        except PlatformError as exc:
            return VerifyResult(ok=False, detail=exc.message)

        handle = getattr(profile, "handle", None) or self.credentials.get("handle")
        followers = getattr(profile, "followers_count", None)
        detail = f"Connected as @{handle}"
        if followers is not None:
            detail += f" ({followers} followers)"
        return VerifyResult(ok=True, detail=detail, account=handle)

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        from atproto_client.exceptions import AtProtocolError

        self.validate(content, options)
        client, profile = await self._client()

        embed = None
        if content.has_images():
            embed = await self._images_embed(client, content.image_paths, content.image_alt)
        elif content.card_link:
            embed = await self._card_embed(client, content)

        try:
            response = await client.send_post(
                text=self._build_text(content), embed=embed, langs=["en"]
            )
        except (AtProtocolError, httpx.HTTPError) as exc:
            raise self._send_failed(exc, "post", "Bluesky rejected the post") from exc

        uri = getattr(response, "uri", None)
        url = None
        handle = getattr(profile, "handle", None) or self.credentials.get("handle")
        if uri and handle:
            # at://did/app.bsky.feed.post/<rkey> -> the human-facing permalink
            rkey = uri.rsplit("/", 1)[-1]
            url = f"https://bsky.app/profile/{handle}/post/{rkey}"

        return PostResult(
            external_id=uri,
            url=url,
            http_status=200,
            response={"uri": uri, "cid": getattr(response, "cid", None)},
        )

    # --- Numbers, and the account's own posts ------------------------------
    # Both read Bluesky's public AppView, which needs no login: likes, reposts
    # and a profile's posts are public on Bluesky. There is no view count.

    supports_metrics = True

    async def fetch_metrics(self, external_id: str) -> Metrics:
        async with build_appview_client() as client:
            data = await _appview(client, "app.bsky.feed.getPosts", {"uris": external_id}, "reading a post")
        posts = data.get("posts") or []
        if not posts:
            raise PostGone(external_id)
        post = posts[0]
        return Metrics(
            likes=as_int(post.get("likeCount")),
            reposts=as_int(post.get("repostCount")),
            replies=as_int(post.get("replyCount")),
            quotes=as_int(post.get("quoteCount")),
        )

    async def fetch_followers(self) -> int | None:
        handle = (self.credentials.get("handle") or "").strip().lstrip("@")
        if not handle:
            raise CredentialsMissing(self.display_name)
        async with build_appview_client() as client:
            data = await _appview(client, "app.bsky.actor.getProfile", {"actor": handle}, "reading the profile")
        return as_int(data.get("followersCount"))

    async def list_recent(self, since: datetime, max_pages: int = MAX_PAGES) -> list[RemotePost]:
        handle = (self.credentials.get("handle") or "").strip().lstrip("@")
        if not handle:
            raise CredentialsMissing(self.display_name)
        found: list[RemotePost] = []
        cursor = None
        async with build_appview_client() as client:
            for _ in range(max_pages):
                params = {"actor": handle, "filter": "posts_no_replies", "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                data = await _appview(client, "app.bsky.feed.getAuthorFeed", params, "listing posts")
                older = False
                for item in data.get("feed") or []:
                    if item.get("reason"):
                        continue  # a repost of someone else's post
                    post = item.get("post") or {}
                    record = post.get("record") or {}
                    if record.get("reply"):
                        continue  # a thread's later post, or a link reply
                    when = parse_time(record.get("createdAt") or post.get("indexedAt"))
                    if when is not None and when < since:
                        older = True
                        continue
                    uri = post.get("uri")
                    if not uri or (post.get("author") or {}).get("handle", handle) != handle:
                        continue
                    found.append(RemotePost(
                        external_id=uri, posted_at=when, text=record.get("text"),
                        url=f"https://bsky.app/profile/{handle}/post/{uri.rsplit('/', 1)[-1]}",
                    ))
                cursor = data.get("cursor")
                if older or not cursor:
                    break
        return found

    # Replies under a post, from the public AppView like the numbers: no login.
    supports_comments = True

    async def list_comments(self, external_id: str) -> list[RemoteComment]:
        handle = (self.credentials.get("handle") or "").strip().lstrip("@").lower()
        async with build_appview_client() as client:
            data = await _appview(client, "app.bsky.feed.getPostThread",
                                  {"uri": external_id, "depth": 10, "parentHeight": 0}, "reading the replies")
        found: list[RemoteComment] = []

        def walk(node: dict, parent: str | None) -> None:
            for reply in node.get("replies") or []:
                if len(found) >= MAX_COMMENTS:
                    return
                post = reply.get("post") or {}
                uri = post.get("uri")
                if not uri:
                    continue  # a blocked or deleted reply shows as a stub
                author = post.get("author") or {}
                record = post.get("record") or {}
                found.append(RemoteComment(
                    external_id=uri, text=record.get("text"), posted_at=parse_time(record.get("createdAt")),
                    author_handle=author.get("handle"), author_name=author.get("displayName") or None,
                    parent_external_id=parent, likes=as_int(post.get("likeCount")),
                    own=bool(handle) and (author.get("handle") or "").lower() == handle,
                ))
                walk(reply, uri)

        walk(data.get("thread") or {}, None)
        return found


APPVIEW = "https://public.api.bsky.app"


def build_appview_client() -> httpx.AsyncClient:
    """The one place the public API client is made, so tests can swap it."""
    return httpx.AsyncClient(base_url=APPVIEW, timeout=httpx.Timeout(20.0, connect=8.0))


async def _appview(client: httpx.AsyncClient, method: str, params: dict, action: str) -> dict:
    try:
        response = await client.get(f"/xrpc/{method}", params=params)
    except httpx.RequestError as exc:
        raise network_error("Bluesky", exc, action) from exc
    if response.status_code == 400 and "NotFound" in response.text:
        raise PostGone(str(params))
    if response.status_code != 200:
        raise http_error("Bluesky", response, action)
    return response.json()
