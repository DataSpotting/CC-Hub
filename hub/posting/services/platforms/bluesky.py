"""Bluesky adapter (AT Protocol).

Credentials are a handle plus an **app password** (Settings -> Privacy and
Security -> App Passwords on bsky.app), never the account password.

At this volume -- a handful of posts a day -- a fresh login per post is
cheaper in complexity than caching and refreshing session strings.
"""

from __future__ import annotations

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

    notes = "300 characters. Up to 4 images. Links are made clickable automatically."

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
            raise PlatformError(
                f"Bluesky login failed: {exc}. Check the handle and app password.",
                retryable=False,
                response=str(exc),
            ) from exc
        return client, profile

    def _build_text(self, content: PostContent):
        """Return text for the API, with link facets where URLs appear.

        Without facets a URL posts as plain text and is not clickable.
        """
        from atproto import client_utils

        text = content.text or ""
        if content.link and content.link not in text:
            text = f"{text}\n\n{content.link}".strip()

        matches = list(_URL_RE.finditer(text))
        if not matches:
            return text

        builder = client_utils.TextBuilder()
        cursor = 0
        for match in matches:
            if match.start() > cursor:
                builder.text(text[cursor : match.start()])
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
            cursor = match.end()

        if cursor < len(text):
            builder.text(text[cursor:])

        return builder

    def _read_image(self, path: Path) -> bytes:
        """Read an image, recompressing if it exceeds the blob limit."""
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
                blob_data = self._read_image(Path(path))
                try:
                    upload = await client.upload_blob(blob_data)
                except AtProtocolError as exc:
                    raise PlatformError(
                        f"Bluesky rejected the image upload: {exc}",
                        retryable=True,
                        response=str(exc),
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
            message = str(exc)
            lowered = message.lower()
            raise PlatformError(
                f"Bluesky rejected the post: {message}",
                retryable="rate" not in lowered,
                rate_limited="rate" in lowered or "429" in message,
                response=message,
            ) from exc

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
