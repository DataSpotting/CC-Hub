"""Bluesky adapter (AT Protocol).

Credentials are a handle plus an **app password** (Settings -> Privacy and
Security -> App Passwords on bsky.app), never the account password.

At this volume -- a handful of posts a day -- a fresh login per post is
cheaper in complexity than caching and refreshing session strings.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any

from services.platforms.base import (
    CredentialsMissing,
    PlatformAdapter,
    PlatformError,
    PlatformField,
    PostContent,
    PostResult,
    VerifyResult,
)

logger = logging.getLogger(__name__)

# Bluesky caps blobs at 1,000,000 bytes. Leave headroom for the encoder.
MAX_BLOB_BYTES = 950_000
MAX_IMAGES = 4

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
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


class BlueskyAdapter(PlatformAdapter):
    name = "bluesky"
    display_name = "Bluesky"
    max_text_length = 300
    supports_images = True
    max_images = MAX_IMAGES
    requires_headline = False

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
        "300 characters. Up to 4 images. Links and #hashtags are made "
        "clickable/searchable automatically."
    )

    def text_length(self, text: str) -> int:
        return count_graphemes(text)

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
        """Log in and return an authenticated client."""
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
            raise self._classify(exc, "Bluesky login failed") from exc
        return client, profile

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
                builder.link(url, url)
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

    # --- Interface ---

    async def verify(self) -> VerifyResult:
        try:
            _client_unused, profile = await self._client()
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
        from atproto import models
        from atproto_client.exceptions import AtProtocolError

        self.validate(content, options)
        client, profile = await self._client()

        embed = None
        if content.has_images():
            images = []
            for path in content.image_paths:
                blob_data = await asyncio.to_thread(self._read_image, Path(path))
                try:
                    upload = await client.upload_blob(blob_data)
                except AtProtocolError as exc:
                    raise self._classify(
                        exc, "Bluesky rejected the image upload"
                    ) from exc
                images.append(
                    models.AppBskyEmbedImages.Image(
                        alt=content.image_alt or "", image=upload.blob
                    )
                )
            embed = models.AppBskyEmbedImages.Main(images=images)

        try:
            response = await client.send_post(
                text=self._build_text(content), embed=embed, langs=["en"]
            )
        except AtProtocolError as exc:
            raise self._classify(exc, "Bluesky rejected the post") from exc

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
