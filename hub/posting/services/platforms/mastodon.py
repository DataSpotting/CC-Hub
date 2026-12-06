"""Mastodon adapter (also Pleroma, Akkoma, GoToSocial -- the same REST API).

Credentials are an instance URL plus an access token, created under
Preferences -> Development -> New application with the ``write:statuses`` and
``write:media`` scopes. No OAuth round trip and no app review: of everything
left on the roadmap this is the cheapest platform to connect.

``httpx`` rather than ``Mastodon.py``: the API is half a dozen endpoints, the
SDK is synchronous and would need a worker thread, and httpx is already a
dependency.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from hub.posting.services.platforms.base import (
    MAX_COMMENTS,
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
    strip_html,
)

logger = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(30.0, connect=10.0)

#: Mastodon's own default. Instances may raise it, so it is an optional field.
DEFAULT_MAX_CHARACTERS = 500
DEFAULT_MAX_IMAGES = 4

#: Every link counts as this many characters however long it is.
URL_WEIGHT = 23

#: How long to wait for the server to finish processing an upload. Large
#: images come back 202 Accepted and are only attachable once processed.
MEDIA_POLL_ATTEMPTS = 10
MEDIA_POLL_SECONDS = 1.5

VISIBILITIES = ("public", "unlisted", "private", "direct")

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
# @user@example.social -- the domain is not counted.
_MENTION_RE = re.compile(r"@(\w+)@[\w.-]+")


def build_client(base_url: str, token: str) -> httpx.AsyncClient:
    """The one place a client is constructed, so tests can swap the transport."""
    return httpx.AsyncClient(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "social-posting-dashboard",
        },
        timeout=TIMEOUT,
        follow_redirects=True,
    )


def _json_dict(response: httpx.Response) -> dict | None:
    """The response body as a JSON object, or None when it is not one."""
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


class MastodonAdapter(PlatformAdapter):
    name = "mastodon"
    display_name = "Mastodon"
    max_text_length = DEFAULT_MAX_CHARACTERS
    supports_images = True
    max_images = DEFAULT_MAX_IMAGES
    supports_gif = True
    supports_threads = True
    requires_headline = False

    credential_fields = (
        PlatformField(
            key="instance_url",
            label="Instance URL",
            secret=False,
            placeholder="https://mastodon.social",
            help_text="The server your account lives on, including https://.",
        ),
        PlatformField(
            key="access_token",
            label="Access token",
            secret=True,
            placeholder="",
            help_text=(
                "Preferences -> Development -> New application, with the "
                "write:statuses and write:media scopes. Copy 'Your access "
                "token'."
            ),
        ),
        PlatformField(
            key="max_characters",
            label="Character limit",
            secret=False,
            required=False,
            placeholder=str(DEFAULT_MAX_CHARACTERS),
            help_text=(
                "Leave blank for 500. Test connection reports what your "
                "instance actually allows."
            ),
        ),
    )

    post_option_fields = (
        PlatformField(
            key="visibility",
            label="Visibility",
            required=False,
            placeholder="public",
            help_text="public, unlisted, private or direct. Defaults to public.",
        ),
        PlatformField(
            key="spoiler_text",
            label="Content warning",
            required=False,
            placeholder="",
            help_text="Hides the post behind this warning until clicked.",
        ),
    )

    notes = (
        "Free, no app review. 500 characters on most instances. Up to 4 images, "
        "each with alt text."
    )

    def __init__(self, credentials: dict[str, Any] | None = None) -> None:
        super().__init__(credentials)
        # Shadows the class attribute for this instance only, so the Compose
        # page still reads 500 off the class as its default.
        configured = self.credentials.get("max_characters")
        if configured:
            try:
                self.max_text_length = max(1, int(configured))
            except (TypeError, ValueError):
                logger.warning(
                    "Ignoring unparseable Mastodon character limit %r", configured
                )

    # --- Counting ---

    def text_length(self, text: str) -> int:
        """Length as Mastodon counts it.

        Two rules of its own: every link counts as 23 characters however long
        it really is, and a remote mention counts only ``@user``, not the
        domain. Counting with ``len()`` would reject posts the server would
        happily accept.
        """
        counted = _URL_RE.sub("x" * URL_WEIGHT, text)
        counted = _MENTION_RE.sub(r"@\1", counted)
        return len(counted)

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        super().validate(content, options)
        options = options or {}

        if len(content.image_paths) > DEFAULT_MAX_IMAGES:
            raise PlatformError(
                f"Mastodon accepts at most {DEFAULT_MAX_IMAGES} images; "
                f"this post has {len(content.image_paths)}.",
                invalid_content=True,
            )

        visibility = (options.get("visibility") or "").strip().lower()
        if visibility and visibility not in VISIBILITIES:
            raise PlatformError(
                f"Unknown Mastodon visibility {visibility!r}. Use one of: "
                + ", ".join(VISIBILITIES),
                invalid_content=True,
            )

    # --- Internals ---

    def _base_url(self) -> str:
        url = (self.credentials.get("instance_url") or "").strip().rstrip("/")
        if not url:
            raise CredentialsMissing("Mastodon")
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        return url

    def _client(self) -> httpx.AsyncClient:
        token = self.credentials.get("access_token")
        if not token:
            raise CredentialsMissing("Mastodon")
        return build_client(self._base_url(), str(token))

    def _compose_text(self, content: PostContent) -> str:
        text = content.text or ""
        if content.link and content.link not in text:
            text = f"{text}\n\n{content.link}".strip()
        return text

    @staticmethod
    def _classify(response: httpx.Response, action: str) -> PlatformError:
        """Turn a failed response into a PlatformError with the right flags."""
        status = response.status_code
        body = _json_dict(response)
        detail = ((body or {}).get("error") or response.text or "")
        detail = str(detail).strip()[:300]

        if status == 429:
            return PlatformError(
                f"Mastodon rate limited this {action}: {detail}",
                http_status=status,
                retryable=True,
                rate_limited=True,
                response=detail,
            )

        if status in (401, 403):
            return PlatformError(
                f"Mastodon rejected the credentials: {detail}. Check the access "
                "token and that it has the write:statuses and write:media "
                "scopes.",
                http_status=status,
                retryable=False,
                response=detail,
            )

        if status == 422:
            return PlatformError(
                f"Mastodon rejected the content: {detail}",
                http_status=status,
                retryable=False,
                invalid_content=True,
                response=detail,
            )

        return PlatformError(
            f"Mastodon {action} failed with HTTP {status}: {detail}",
            http_status=status,
            # 5xx and anything unrecognised are worth another attempt; a 4xx
            # is the server telling us the request itself is wrong.
            retryable=status >= 500,
            response=detail,
        )

    @staticmethod
    def _network_error(exc: httpx.RequestError, action: str) -> PlatformError:
        return PlatformError(
            f"Could not reach the Mastodon instance to {action}: {exc}",
            retryable=True,
            response=str(exc),
        )

    async def _upload_image(
        self, client: httpx.AsyncClient, path: Path, alt: str | None
    ) -> str:
        """Upload one image and return its media id, waiting for processing."""
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files = {"file": (path.name, path.read_bytes(), mime)}
        data = {"description": alt} if alt else None

        try:
            response = await client.post("/api/v2/media", files=files, data=data)
        except httpx.RequestError as exc:
            raise self._network_error(exc, "upload an image") from exc

        if response.status_code not in (200, 202):
            raise self._classify(response, "image upload")

        media_id = str((_json_dict(response) or {}).get("id") or "")
        if not media_id:
            raise PlatformError(
                "Mastodon accepted the image but returned no media id.",
                retryable=True,
                response=response.text[:300],
            )

        # 202 means the server is still processing it. Attaching an unprocessed
        # id can be rejected, so wait for it to be ready.
        if response.status_code == 202:
            await self._await_media(client, media_id, path.name)

        return media_id

    async def _await_media(
        self, client: httpx.AsyncClient, media_id: str, name: str
    ) -> None:
        for _ in range(MEDIA_POLL_ATTEMPTS):
            await asyncio.sleep(MEDIA_POLL_SECONDS)
            try:
                check = await client.get(f"/api/v1/media/{media_id}")
            except httpx.RequestError as exc:
                raise self._network_error(exc, "check an upload") from exc

            if check.status_code == 200:
                return
            # 206 is "still processing"; anything else is a real failure.
            if check.status_code != 206:
                raise self._classify(check, "image processing")

        raise PlatformError(
            f"Mastodon was still processing {name} after "
            f"{MEDIA_POLL_ATTEMPTS * MEDIA_POLL_SECONDS:.0f}s.",
            retryable=True,
        )

    @staticmethod
    def _idempotency_key(text: str, visibility: str, spoiler: str) -> str:
        """A key derived from the content, not a fresh random one.

        Mastodon drops a repeat of the same key for about an hour, which is
        what makes it useful here: if a request succeeds but the response is
        lost, the retry lands on the same key and does not double-post. A
        random key per call would protect against nothing.

        The trade is that deliberately posting identical text twice inside an
        hour is silently deduplicated. For a quote poster with a cooldown
        measured in months, that only happens by accident.
        """
        digest = hashlib.sha256(
            "\x00".join([text, visibility, spoiler]).encode("utf-8")
        )
        return digest.hexdigest()

    # --- Interface ---

    async def post_reply(
        self,
        root: PostResult,
        parent: PostResult,
        text: str,
        options: dict[str, Any] | None = None,
        images: list[Path] | None = None,
    ) -> PostResult:
        """A reply under ``parent``, with the thread's own visibility and warning."""
        if not parent.external_id:
            raise PlatformError("Mastodon: a post in this thread has no recorded id to reply to.")
        options = options or {}
        visibility = (options.get("visibility") or "public").strip().lower()
        spoiler = (options.get("spoiler_text") or "").strip()
        body = self._compose_text(PostContent(text=text))
        payload: dict[str, Any] = {
            "status": body,
            "visibility": visibility,
            "in_reply_to_id": parent.external_id,
        }
        if spoiler:
            payload["spoiler_text"] = spoiler
        async with self._client() as client:
            if images:
                payload["media_ids"] = [
                    await self._upload_image(client, Path(path), None) for path in images
                ]
            try:
                response = await client.post(
                    "/api/v1/statuses",
                    json=payload,
                    # The parent is part of the key: two replies with the same
                    # words in different places are different posts.
                    headers={
                        "Idempotency-Key": self._idempotency_key(
                            f"{parent.external_id}\x00{body}\x00" + "\x00".join(Path(p).name for p in images or []),
                            visibility, spoiler
                        )
                    },
                )
            except httpx.RequestError as exc:
                raise self._network_error(exc, "reply") from exc
            if response.status_code != 200:
                raise self._classify(response, "reply")
            status = _json_dict(response)
            if status is None:
                raise maybe_published(self.display_name, "reply", "an unreadable answer")
        return PostResult(
            external_id=str(status.get("id")) if status.get("id") else None,
            url=status.get("url"),
            http_status=200,
            response={"id": status.get("id"), "url": status.get("url")},
        )

    async def verify(self) -> VerifyResult:
        try:
            client = self._client()
        except CredentialsMissing as exc:
            return VerifyResult(ok=False, detail=str(exc))

        async with client:
            try:
                response = await client.get("/api/v1/accounts/verify_credentials")
            except httpx.RequestError as exc:
                return VerifyResult(
                    ok=False,
                    detail=f"Could not reach {self._base_url()}: {exc}",
                )

            if response.status_code != 200:
                return VerifyResult(
                    ok=False, detail=self._classify(response, "verification").message
                )

            account = response.json()
            handle = account.get("acct") or account.get("username") or "?"
            followers = account.get("followers_count")

            detail = f"Connected as @{handle}"
            if followers is not None:
                detail += f" ({followers} followers)"

            limit = await self._instance_limit(client)
            if limit:
                detail += f". This instance allows {limit} characters"
                if limit != self.max_text_length:
                    detail += (
                        f"; posts here are checked against {self.max_text_length}"
                    )

            return VerifyResult(ok=True, detail=detail, account=handle)

    async def _instance_limit(self, client: httpx.AsyncClient) -> int | None:
        """The instance's character limit, or None if it will not say.

        v2 first, then v1: Mastodon 4 deprecated the v1 endpoint, but Pleroma,
        Akkoma and older servers only have that one.
        """
        for path in ("/api/v2/instance", "/api/v1/instance"):
            try:
                response = await client.get(path)
            except httpx.RequestError:
                return None
            if response.status_code != 200:
                continue
            try:
                statuses = response.json().get("configuration", {}).get("statuses", {})
                value = statuses.get("max_characters")
            except ValueError:
                continue
            if isinstance(value, int) and value > 0:
                return value
        return None

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        options = options or {}
        self.validate(content, options)

        text = self._compose_text(content)
        visibility = (options.get("visibility") or "public").strip().lower()
        spoiler = (options.get("spoiler_text") or "").strip()

        async with self._client() as client:
            media_ids = [
                await self._upload_image(client, Path(path), content.image_alt)
                for path in content.image_paths
            ]

            payload: dict[str, Any] = {"status": text, "visibility": visibility}
            if media_ids:
                payload["media_ids"] = media_ids
            if spoiler:
                payload["spoiler_text"] = spoiler

            try:
                response = await client.post(
                    "/api/v1/statuses",
                    json=payload,
                    # The photos are part of the key: their copies are named after
                    # the post (post-<id>.jpg), so two photo posts with the same
                    # caption -- or none -- are two posts, while a retry of this
                    # one still sends the same key.
                    headers={
                        "Idempotency-Key": self._idempotency_key(
                            "\x00".join([text, *(Path(p).name for p in content.image_paths)]),
                            visibility,
                            spoiler,
                        )
                    },
                )
            except httpx.RequestError as exc:
                raise self._network_error(exc, "publish") from exc

            if response.status_code != 200:
                raise self._classify(response, "post")

            status = _json_dict(response)
            if status is None:
                raise maybe_published(self.display_name, "post", "an unreadable answer")

        return PostResult(
            external_id=str(status.get("id")) if status.get("id") else None,
            url=status.get("url"),
            http_status=200,
            response={"id": status.get("id"), "url": status.get("url")},
        )

    # --- Numbers, and the account's own posts ------------------------------

    supports_metrics = True

    async def fetch_metrics(self, external_id: str) -> Metrics:
        async with self._client() as client:
            try:
                response = await client.get(f"/api/v1/statuses/{external_id}")
            except httpx.RequestError as exc:
                raise network_error("Mastodon", exc, "reading a post") from exc
        if response.status_code == 404:
            raise PostGone(external_id)
        if response.status_code != 200:
            raise http_error("Mastodon", response, "reading a post")
        status = response.json()
        return Metrics(
            likes=as_int(status.get("favourites_count")),
            reposts=as_int(status.get("reblogs_count")),
            replies=as_int(status.get("replies_count")),
        )

    async def fetch_followers(self) -> int | None:
        async with self._client() as client:
            try:
                response = await client.get("/api/v1/accounts/verify_credentials")
            except httpx.RequestError as exc:
                raise network_error("Mastodon", exc, "reading the account") from exc
        if response.status_code != 200:
            raise http_error("Mastodon", response, "reading the account")
        return as_int(response.json().get("followers_count"))

    async def list_recent(self, since: datetime, max_pages: int = MAX_PAGES) -> list[RemotePost]:
        found: list[RemotePost] = []
        async with self._client() as client:
            try:
                me = await client.get("/api/v1/accounts/verify_credentials")
                if me.status_code != 200:
                    raise http_error("Mastodon", me, "finding the account")
                account_id = me.json().get("id")
                max_id = None
                for _ in range(max_pages):
                    params = {"exclude_replies": "true", "exclude_reblogs": "true", "limit": 40}
                    if max_id:
                        params["max_id"] = max_id
                    page = await client.get(f"/api/v1/accounts/{account_id}/statuses", params=params)
                    if page.status_code != 200:
                        raise http_error("Mastodon", page, "listing posts")
                    statuses = page.json() or []
                    older = False
                    for status in statuses:
                        if status.get("in_reply_to_id"):
                            # exclude_replies keeps replies to oneself, which is
                            # what a thread's later posts are: top level only.
                            continue
                        when = parse_time(status.get("created_at"))
                        if when is not None and when < since:
                            older = True
                            continue
                        found.append(RemotePost(
                            external_id=str(status.get("id")), posted_at=when,
                            text=strip_html(status.get("content")), url=status.get("url"),
                        ))
                    if older or not statuses:
                        break
                    max_id = statuses[-1].get("id")
            except httpx.RequestError as exc:
                raise network_error("Mastodon", exc, "listing posts") from exc
        return found

    supports_comments = True

    async def list_comments(self, external_id: str) -> list[RemoteComment]:
        async with self._client() as client:
            try:
                me = await client.get("/api/v1/accounts/verify_credentials")
                if me.status_code != 200:
                    raise http_error("Mastodon", me, "finding the account")
                response = await client.get(f"/api/v1/statuses/{external_id}/context")
            except httpx.RequestError as exc:
                raise network_error("Mastodon", exc, "reading the replies") from exc
        if response.status_code == 404:
            raise PostGone(external_id)
        if response.status_code != 200:
            raise http_error("Mastodon", response, "reading the replies")
        mine = str(me.json().get("id"))
        found = []
        for status in (response.json() or {}).get("descendants") or []:
            account = status.get("account") or {}
            parent = status.get("in_reply_to_id")
            found.append(RemoteComment(
                external_id=str(status.get("id")), text=strip_html(status.get("content")),
                posted_at=parse_time(status.get("created_at")), author_handle=account.get("acct"),
                author_name=account.get("display_name") or None,
                # Under the post itself, the parent is the post: kept as None, like the other platforms.
                parent_external_id=None if str(parent) == str(external_id) else (str(parent) if parent else None),
                likes=as_int(status.get("favourites_count")), own=str(account.get("id")) == mine,
            ))
            if len(found) >= MAX_COMMENTS:
                break
        return found

