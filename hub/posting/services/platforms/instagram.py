"""Instagram adapter (Graph API, Content Publishing).

Instagram's publishing API lives under graph.facebook.com -- the same host
and pinned version Facebook uses, not graph.threads.net -- but the flow it
takes is Threads' shape, not Facebook's: create a media container from an
image URL, wait for Meta to finish fetching and processing it, then publish
the container. Meta fetches the image itself rather than accepting bytes, so
this only works when PUBLIC_BASE_URL is a public HTTPS address serving
/media/generated/, exactly like Threads.

Two things Threads does not have to deal with: Instagram has no text-only
post type at all (``validate`` refuses one outright), and only ever accepts
a JPEG -- true today because the renderer's only output format is JPEG, but
worth keeping as an explicit check here rather than an assumption borrowed
from another module.

Credentials are the Instagram Business Account id and the same kind of
long-lived Page access token Facebook uses (they are typically the same
Facebook app and Page, so scripts/meta_token.py's token works here too).

Unverified against a real account or Meta's current docs, same caveat as the
rest of the Meta work in this app: the container's status field is assumed
to be ``status_code`` (Instagram's documented name), not ``status`` as
Threads uses -- confirm this before relying on it in production.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from hub.posting.config import settings
from hub.posting.services.image_service import crop_to_ratio
from hub.posting.services.platforms.base import (
    MAX_COMMENTS,
    CredentialsMissing,
    Metrics,
    PlatformAdapter,
    PlatformError,
    PlatformField,
    PostContent,
    PostResult,
    RemoteComment,
    RemotePost,
    VerifyResult,
    maybe_published,
)
from hub.posting.services.platforms.meta_graph import (
    GRAPH_VERSION,
    TIMEOUT,
    appsecret_proof,
    debug_token,
    graph_error,
    graph_get,
    graph_insights,
    is_container_not_ready,
    network_error,
    public_url_for,
)
from hub.posting.services.platforms.metrics_http import MAX_PAGES, as_int, parse_time

logger = logging.getLogger(__name__)

API_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
#: "Instagram API with Instagram Login" tokens (they start with ``IG``) are only
#: understood by this host; graph.facebook.com answers them with code 190,
#: "Cannot parse access token", however valid they are.
INSTAGRAM_LOGIN_API_BASE = f"https://graph.instagram.com/{GRAPH_VERSION}"
INSTAGRAM_LOGIN_TOKEN_PREFIX = "IG"
#: Instagram's caption cap.
MAX_CHARACTERS = 2200
#: A carousel holds 2 to 10 items (Meta's documented limits, not yet checked
#: against a real account like the rest of this adapter).
MAX_CAROUSEL_ITEMS = 10
#: Instagram's documented cap on alt_text (the "Photo description" field).
MAX_ALT_TEXT_CHARACTERS = 1000

#: Same reasoning as Threads: Meta suggests waiting for a container to finish
#: processing before publishing it.
CONTAINER_POLL_ATTEMPTS = 10
CONTAINER_POLL_SECONDS = 3.0

#: Publishing a container Meta has only just created can come back as "does
#: not exist" -- the publish endpoint lags behind creation, the same race
#: Threads has. Retrying the same container a moment later works, and cannot
#: double-post: that answer means it was not published.
PUBLISH_ATTEMPTS = 3
PUBLISH_RETRY_SECONDS = 2.0


def build_client(base_url: str = API_BASE) -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport."""
    return httpx.AsyncClient(base_url=base_url, timeout=TIMEOUT)


def is_instagram_login_token(token: str) -> bool:
    return token.startswith(INSTAGRAM_LOGIN_TOKEN_PREFIX)


class InstagramAdapter(PlatformAdapter):
    name = "instagram"
    display_name = "Instagram"
    max_text_length = MAX_CHARACTERS
    supports_images = True
    max_images = MAX_CAROUSEL_ITEMS
    requires_headline = False

    credential_fields = (
        PlatformField(
            key="ig_user_id",
            label="Instagram Business Account ID",
            help_text=(
                "Not your @handle. Printed by scripts/meta_token.py alongside "
                "the Page id, if the Page has an Instagram account linked."
            ),
        ),
        PlatformField(
            key="access_token",
            label="Access token",
            secret=True,
            help_text=(
                "The same kind of Page access token Facebook uses -- run "
                "scripts/meta_token.py to get one that does not expire."
            ),
        ),
        PlatformField(
            key="app_secret",
            label="App secret",
            secret=True,
            required=False,
            help_text=(
                "Only needed if the app has 'Require App Secret' switched on "
                "(App settings -> Advanced)."
            ),
        ),
    )

    post_option_fields = (
        PlatformField(
            key="description",
            label="Photo description",
            required=False,
            placeholder="A person reading a book by a window",
            help_text=(
                "Read by screen readers -- Instagram's own accessibility "
                "field, separate from the caption. Leave blank to fall back "
                "to the quote text."
            ),
        ),
    )

    notes = (
        "One image required -- Instagram has no text-only post. JPEG only, "
        "fetched from a public HTTPS address (the droplet); a caption over "
        "2200 characters is rejected. Capped at 100 posts per rolling 24h."
    )

    # --- Internals ---

    def _token(self) -> str:
        token = self.credentials.get("access_token")
        if not token:
            raise CredentialsMissing(self.display_name)
        return str(token)

    def _user(self) -> str:
        user_id = self.credentials.get("ig_user_id")
        if not user_id:
            raise CredentialsMissing(self.display_name)
        return str(user_id)

    def _client(self) -> httpx.AsyncClient:
        """A client for the host this token belongs to."""
        if is_instagram_login_token(self._token()):
            return build_client(INSTAGRAM_LOGIN_API_BASE)
        return build_client()

    def _auth(self) -> dict[str, str]:
        token = self._token()
        params = {"access_token": token}
        secret = self.credentials.get("app_secret")
        # appsecret_proof belongs to the Facebook-login flow only.
        if secret and not is_instagram_login_token(token):
            params["appsecret_proof"] = appsecret_proof(str(secret), token)
        return params

    def _compose_caption(self, content: PostContent) -> str:
        text = (content.text or "").strip()
        if content.link and content.link not in text:
            text = f"{text}\n\n{content.link}".strip()
        return text

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        super().validate(content, options)

        if not content.has_images():
            raise PlatformError(
                "Instagram has no text-only post; this one needs an image.",
                invalid_content=True,
            )
        if len(content.image_paths) > MAX_CAROUSEL_ITEMS:
            raise PlatformError(
                f"Instagram carousels hold at most {MAX_CAROUSEL_ITEMS} images; "
                f"this post has {len(content.image_paths)}.",
                invalid_content=True,
            )

        for path in content.image_paths:
            if path.suffix.lower() not in (".jpg", ".jpeg"):
                raise PlatformError(
                    f"Instagram only accepts JPEG images; {path.name} is not one.",
                    invalid_content=True,
                )

        if not settings.media_is_public:
            raise PlatformError(
                "Instagram fetches images from a public HTTPS address, and "
                f"PUBLIC_BASE_URL ({settings.public_base_url}) is not one Meta can "
                "reach. Posting to Instagram only works from the droplet.",
                invalid_content=True,
            )
        for path in content.image_paths:
            if public_url_for(path) is None:
                raise PlatformError(
                    "Instagram can only post a generated quote card or an image "
                    "post's public copy -- other images are not served publicly, "
                    "so Meta could not fetch them.",
                    invalid_content=True,
                )

    async def _call(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        action: str,
        publishes: bool = False,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            response = await client.request(method, path, params=params)
        except httpx.RequestError as exc:
            raise network_error(
                exc, platform=self.display_name, action=action, publishes=publishes
            ) from exc
        if response.status_code != 200:
            raise graph_error(response, platform=self.display_name, action=action)
        try:
            return response.json()
        except ValueError as exc:
            if publishes:
                # A 200 is Meta saying yes; only its body is unreadable.
                raise maybe_published(self.display_name, action, "an unreadable answer") from exc
            raise PlatformError(
                f"{self.display_name} returned something that is not JSON.",
                retryable=True,
                response=response.text[:300],
            ) from exc

    async def _await_container(self, client: httpx.AsyncClient, container: str) -> None:
        for _ in range(CONTAINER_POLL_ATTEMPTS):
            state = await self._call(
                client,
                "GET",
                f"/{container}",
                action="media check",
                params={"fields": "status_code", **self._auth()},
            )
            status = state.get("status_code")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise PlatformError(
                    f"Instagram could not process the image: {status}",
                    # Usually Meta failing to fetch or accept the file, which a
                    # second attempt will not change.
                    invalid_content=True,
                    response=state,
                )
            await asyncio.sleep(CONTAINER_POLL_SECONDS)

        raise PlatformError(
            "Instagram was still processing the image after "
            f"{CONTAINER_POLL_ATTEMPTS * CONTAINER_POLL_SECONDS:.0f}s.",
            retryable=True,
        )

    @staticmethod
    def _container_id(created: dict[str, Any]) -> str:
        container = created.get("id")
        if not container:
            raise PlatformError(
                "Instagram accepted the post but returned no container id.",
                retryable=True,
                response=created,
            )
        return str(container)

    async def _create_carousel(
        self,
        client: httpx.AsyncClient,
        user: str,
        images: list[Path],
        caption: str,
        description: str | None,
    ) -> str:
        """A carousel is one container per image, then one that holds them.

        Each child must be processed before the parent can name it, so they
        are all polled first. The parent is returned unpolled; the caller waits
        on it the same way it does for a single image.
        """
        children: list[str] = []
        for image in images:
            params: dict[str, Any] = {
                "image_url": public_url_for(image),
                "is_carousel_item": "true",
                **self._auth(),
            }
            if description:
                params["alt_text"] = description
            created = await self._call(
                client, "POST", f"/{user}/media", action="carousel item", params=params
            )
            children.append(self._container_id(created))

        for child in children:
            await self._await_container(client, child)

        parent = await self._call(
            client,
            "POST",
            f"/{user}/media",
            action="carousel",
            params={
                "media_type": "CAROUSEL",
                "children": ",".join(children),
                "caption": caption,
                **self._auth(),
            },
        )
        return self._container_id(parent)

    async def _publish(
        self, client: httpx.AsyncClient, user: str, container: str
    ) -> dict[str, Any]:
        """Publish a container, riding out Meta's lag behind its own creation."""
        for attempt in range(1, PUBLISH_ATTEMPTS + 1):
            try:
                return await self._call(
                    client,
                    "POST",
                    f"/{user}/media_publish",
                    action="publish",
                    publishes=True,
                    params={"creation_id": container, **self._auth()},
                )
            except PlatformError as exc:
                if not is_container_not_ready(exc) or attempt == PUBLISH_ATTEMPTS:
                    raise
                logger.info(
                    "Instagram has not caught up with container %s yet; retrying "
                    "the publish (attempt %d of %d)",
                    container,
                    attempt + 1,
                    PUBLISH_ATTEMPTS,
                )
                await asyncio.sleep(PUBLISH_RETRY_SECONDS * attempt)
        raise AssertionError("unreachable")  # the loop returns or raises

    # --- Interface ---

    async def verify(self) -> VerifyResult:
        try:
            auth = self._auth()
            user = self._user()
        except CredentialsMissing as exc:
            return VerifyResult(ok=False, detail=str(exc))

        async with self._client() as client:
            try:
                me = await self._call(
                    client,
                    "GET",
                    f"/{user}",
                    action="verification",
                    params={"fields": "id,username", **auth},
                )
            except PlatformError as exc:
                return VerifyResult(ok=False, detail=exc.message)

        handle = me.get("username") or me.get("id") or "?"
        detail = f"Connected as @{handle}"
        if not settings.media_is_public:
            detail += ". PUBLIC_BASE_URL needs to be a public HTTPS address to post"
        return VerifyResult(ok=True, detail=detail, account=handle)

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        self.validate(content, options)
        user = self._user()

        # Instagram alone refuses a photo that is too tall or too wide, so the
        # crop lives here rather than in the shared image copy: Bluesky,
        # Mastodon and Facebook get the whole photo. Beside the original, so
        # it is under generated/ and fetchable, and named so it can be found
        # again to delete.
        images = []
        for original in content.image_paths:
            source = Path(original)
            try:
                images.append(
                    await asyncio.to_thread(
                        crop_to_ratio, source, source.with_name(f"{source.stem}-ig.jpg")
                    )
                )
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                # The photo itself cannot be read or is too large to decode:
                # the same file fails the same way on every retry.
                raise PlatformError(
                    f"Instagram: the photo {source.name} could not be prepared ({exc}).",
                    invalid_content=True,
                ) from exc

        description = ((options or {}).get("description") or "").strip() or content.image_alt
        if description:
            # Instagram's own composer calls this "Photo description" -- an
            # accessibility field read by screen readers, distinct from the
            # caption. The per-post option wins when set; otherwise this falls
            # back to content_builder's image_alt, which quote posts already fill.
            description = description[:MAX_ALT_TEXT_CHARACTERS]

        caption = self._compose_caption(content)

        async with self._client() as client:
            if len(images) == 1:
                params: dict[str, Any] = {
                    "image_url": public_url_for(images[0]),
                    "caption": caption,
                    **self._auth(),
                }
                if description:
                    params["alt_text"] = description
                created = await self._call(
                    client, "POST", f"/{user}/media", action="post", params=params
                )
                container = self._container_id(created)
            else:
                container = await self._create_carousel(
                    client, user, images, caption, description
                )

            await self._await_container(client, container)
            published = await self._publish(client, user, container)

            post_id = published.get("id")
            permalink = None
            if post_id:
                try:
                    details = await self._call(
                        client,
                        "GET",
                        f"/{post_id}",
                        action="permalink lookup",
                        params={"fields": "permalink", **self._auth()},
                    )
                    permalink = details.get("permalink")
                except PlatformError:
                    # It is published; a missing link is not a failed post.
                    logger.info("Instagram post %s published; permalink unavailable", post_id)

        return PostResult(
            external_id=str(post_id) if post_id else None,
            url=permalink,
            http_status=200,
            response={"id": post_id, "container": container, "images": len(images)},
        )

    # --- Numbers, and the account's own posts -------------------------------
    # --- Keeping the token alive -------------------------------------------
    # An Instagram-login token lasts 60 days and can be renewed, like Threads';
    # one made through Facebook cannot be renewed here, but debug_token says
    # when it ends.

    def renews_token(self) -> bool:
        return bool(self.credentials.get("access_token")) and is_instagram_login_token(self._token())

    async def refresh_credentials(self) -> dict[str, Any] | None:
        if not self.renews_token():
            return None
        async with build_client(INSTAGRAM_LOGIN_API_BASE) as client:
            # Unversioned, unlike the rest of the Instagram-login API.
            renewed = await self._call(
                client, "GET", "https://graph.instagram.com/refresh_access_token",
                action="token refresh",
                params={"grant_type": "ig_refresh_token", "access_token": self._token()},
            )
        token = renewed.get("access_token")
        if not token:
            raise PlatformError("Instagram answered the token refresh without a token.", response=renewed)
        return {"access_token": token, "expires_in": renewed.get("expires_in")}

    async def check_token(self):
        if self.renews_token():
            return None  # renewal reports the expiry instead
        async with build_client() as client:
            return await debug_token(client, self._auth(), platform=self.display_name)

    # Likes and comments come with the media itself; reach, saves and views are
    # insights and need instagram_manage_insights (instagram_business_manage_
    # insights for an Instagram-login token).

    supports_metrics = True
    metrics_permission = "instagram_manage_insights"

    async def fetch_followers(self) -> int | None:
        async with self._client() as client:
            account = await graph_get(
                client, f"/{self._user()}", {**self._auth(), "fields": "followers_count"},
                platform=self.display_name, action="reading the account",
            )
        return as_int(account.get("followers_count"))

    async def fetch_metrics(self, external_id: str) -> Metrics:
        auth = self._auth()
        async with self._client() as client:
            media = await graph_get(
                client, f"/{external_id}", {**auth, "fields": "like_count,comments_count"},
                platform=self.display_name, action="reading a post",
            )
            insights, missing = await graph_insights(
                client, f"/{external_id}/insights", {**auth, "metric": "reach,saved,views,shares"},
                platform=self.display_name, permission="instagram_manage_insights",
            )
        return Metrics(
            likes=as_int(media.get("like_count")),
            replies=as_int(media.get("comments_count")),
            reposts=insights.get("shares"),
            views=insights.get("views"),
            saves=insights.get("saved"),
            extra={"reach": insights["reach"]} if "reach" in insights else {},
            missing=missing,
        )

    async def list_recent(self, since: datetime, max_pages: int = MAX_PAGES) -> list[RemotePost]:
        auth = self._auth()
        params = {**auth, "fields": "id,caption,timestamp,permalink,media_product_type", "limit": 50}
        found: list[RemotePost] = []
        async with self._client() as client:
            path = f"/{self._user()}/media"
            for _ in range(max_pages):
                data = await self._call(client, "GET", path, action="listing posts", params=params)
                older = False
                for row in data.get("data") or []:
                    when = parse_time(row.get("timestamp"))
                    if when is not None and when < since:
                        older = True
                        continue
                    if row.get("media_product_type") == "STORY":
                        continue
                    found.append(RemotePost(
                        external_id=str(row.get("id")), posted_at=when,
                        text=row.get("caption"), url=row.get("permalink"),
                    ))
                after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
                if older or not after or not (data.get("paging") or {}).get("next"):
                    break
                params = {**params, "after": after}
        return found

    # Comments with their replies (Meta nests replies one level under a comment).
    supports_comments = True
    comments_permission = "instagram_manage_comments"

    async def list_comments(self, external_id: str) -> list[RemoteComment]:
        fields = "id,text,timestamp,username,like_count,from"
        params = {**self._auth(), "limit": 50, "fields": f"{fields},replies{{{fields}}}"}
        mine = self._user()
        found: list[RemoteComment] = []

        def one(row: dict, parent: str | None) -> RemoteComment:
            author = row.get("from") or {}
            return RemoteComment(
                external_id=str(row.get("id")), text=row.get("text"), posted_at=parse_time(row.get("timestamp")),
                author_handle=row.get("username") or author.get("username"), parent_external_id=parent,
                likes=as_int(row.get("like_count")), own=str(author.get("id") or "") == mine,
            )

        async with self._client() as client:
            while len(found) < MAX_COMMENTS:
                data = await graph_get(client, f"/{external_id}/comments", params, platform=self.display_name,
                                       action="reading the comments")
                for row in data.get("data") or []:
                    found.append(one(row, None))
                    found += [one(r, str(row.get("id"))) for r in ((row.get("replies") or {}).get("data") or [])]
                after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
                if not after or not (data.get("paging") or {}).get("next"):
                    break
                params = {**params, "after": after}
        return found[:MAX_COMMENTS]

