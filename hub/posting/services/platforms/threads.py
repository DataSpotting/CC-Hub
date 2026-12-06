"""Threads adapter (graph.threads.net).

Publishing is two steps: create a media container, then publish it. Text
posts work from anywhere. Image posts do not send bytes -- Meta fetches the
image from a URL -- so they only work when PUBLIC_BASE_URL is a public HTTPS
address serving /media/generated/, which in practice means the droplet.

Tokens are long-lived but not forever: 60 days, renewable once a token is at
least a day old. ``refresh_credentials`` does the renewing and
``services/token_refresh`` calls it from the daily job; without that, posting
stops two months after setup with no warning.

No App Review is needed to post as yourself: add your account as a Threads
Tester on the app and leave it in Development mode.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from hub.posting.config import settings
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
    TIMEOUT,
    graph_error,
    graph_get,
    graph_insights,
    is_container_not_ready,
    network_error,
    public_url_for,
)
from hub.posting.services.platforms.metrics_http import MAX_PAGES, as_int, parse_time

logger = logging.getLogger(__name__)

HOST = "https://graph.threads.net"
API_BASE = f"{HOST}/v1.0"
MAX_CHARACTERS = 500

#: Meta suggests waiting for an image container to finish processing before
#: publishing it; publishing early fails. Bounded, like Mastodon's media poll.
CONTAINER_POLL_ATTEMPTS = 10
CONTAINER_POLL_SECONDS = 3.0

#: Publishing a container Meta has only just created can come back as "does
#: not exist" (code 24, subcode 4279009) -- the publish endpoint lags behind
#: creation. Retrying the same container a moment later works, and cannot
#: double-post: that answer means it was not published.
PUBLISH_ATTEMPTS = 3
PUBLISH_RETRY_SECONDS = 2.0


def build_client() -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport."""
    return httpx.AsyncClient(base_url=HOST, timeout=TIMEOUT)


#: A carousel holds 2 to 20 items (Meta's documented limits, not yet checked
#: against a real account like the rest of this adapter).
MAX_CAROUSEL_ITEMS = 20


class ThreadsAdapter(PlatformAdapter):
    name = "threads"
    display_name = "Threads"
    max_text_length = MAX_CHARACTERS
    supports_images = True
    max_images = MAX_CAROUSEL_ITEMS
    #: Threads honours one tag per post, and that is what Topic is -- a run of
    #: #tags in the text would mostly show as plain words.
    uses_hashtags = False
    topic_option = "topic_tag"
    supports_link_comment = True
    supports_threads = True
    no_link_in_first_post = True
    link_in_comment_default = True
    requires_headline = False

    credential_fields = (
        PlatformField(
            key="user_id",
            label="Threads user ID",
            required=False,
            placeholder="me",
            help_text="Leave blank to post as whoever the token belongs to.",
        ),
        PlatformField(
            key="access_token",
            label="Long-lived access token",
            secret=True,
            help_text=(
                "Lasts 60 days. It is renewed automatically once a week, so "
                "you should only need to paste it once."
            ),
        ),
    )

    post_option_fields = (
        PlatformField(
            key="topic_tag",
            label="Topic",
            required=False,
            placeholder="Motivation",
            help_text=(
                "One topic Threads can use to surface this post to people "
                "browsing it, e.g. Motivation or Books. Leave blank for none."
            ),
        ),
    )

    notes = (
        "500 characters, with emoji counting as several. Images need the app on "
        "a public HTTPS address (the droplet); text works anywhere. Token renews "
        "itself weekly. An optional topic tag helps the post be found by topic."
    )

    # --- Counting ---

    counts_bytes = True

    def text_length(self, text: str) -> int:
        """Length as Threads counts it: emoji by their UTF-8 byte length.

        A rocket emoji is four of the 500, not one. Counting the whole text in
        UTF-8 bytes over-counts accented letters slightly -- a harmless error
        in the safe direction, where counting characters would let an emoji-
        heavy post through validation and have it rejected at send.
        """
        return len(text.encode("utf-8"))

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        super().validate(content, options)
        if not content.has_images():
            return

        if len(content.image_paths) > MAX_CAROUSEL_ITEMS:
            raise PlatformError(
                f"Threads carousels hold at most {MAX_CAROUSEL_ITEMS} images; "
                f"this post has {len(content.image_paths)}.",
                invalid_content=True,
            )
        if not settings.media_is_public:
            raise PlatformError(
                "Threads fetches images from a public HTTPS address, and "
                f"PUBLIC_BASE_URL ({settings.public_base_url}) is not one Meta can "
                "reach. Image posts to Threads work from the droplet; text posts "
                "work anywhere.",
                invalid_content=True,
            )
        for path in content.image_paths:
            if public_url_for(path) is None:
                raise PlatformError(
                    "Threads can only post a generated quote card or an image "
                    "post's public copy -- other images are not served publicly, "
                    "so Meta could not fetch them.",
                    invalid_content=True,
                )

    # --- Internals ---

    def _token(self) -> str:
        token = self.credentials.get("access_token")
        if not token:
            raise CredentialsMissing(self.display_name)
        return str(token)

    def _user(self) -> str:
        return (str(self.credentials.get("user_id") or "").strip()) or "me"

    def _compose_text(self, content: PostContent) -> str:
        text = (content.text or "").strip()
        if content.link and content.link not in text:
            text = f"{text}\n\n{content.link}".strip()
        return text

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
                "Threads returned something that is not JSON.",
                retryable=True,
                response=response.text[:300],
            ) from exc

    async def _await_container(self, client: httpx.AsyncClient, container: str) -> None:
        for _ in range(CONTAINER_POLL_ATTEMPTS):
            state = await self._call(
                client,
                "GET",
                f"/v1.0/{container}",
                action="media check",
                params={"fields": "status,error_message", "access_token": self._token()},
            )
            status = state.get("status")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise PlatformError(
                    f"Threads could not process the image: "
                    f"{state.get('error_message') or status}",
                    # Usually Meta failing to fetch or accept the file, which a
                    # second attempt will not change.
                    invalid_content=True,
                    response=state,
                )
            await asyncio.sleep(CONTAINER_POLL_SECONDS)

        raise PlatformError(
            "Threads was still processing the image after "
            f"{CONTAINER_POLL_ATTEMPTS * CONTAINER_POLL_SECONDS:.0f}s.",
            retryable=True,
        )

    @staticmethod
    def _container_id(created: dict[str, Any]) -> str:
        container = created.get("id")
        if not container:
            raise PlatformError(
                "Threads accepted the post but returned no container id.",
                retryable=True,
                response=created,
            )
        return str(container)

    async def _publish(
        self, client: httpx.AsyncClient, user: str, container: str, token: str
    ) -> dict[str, Any]:
        """Publish a container, riding out Meta's lag behind its own creation."""
        for attempt in range(1, PUBLISH_ATTEMPTS + 1):
            try:
                return await self._call(
                    client,
                    "POST",
                    f"/v1.0/{user}/threads_publish",
                    action="publish",
                    publishes=True,
                    params={"creation_id": container, "access_token": token},
                )
            except PlatformError as exc:
                if not is_container_not_ready(exc) or attempt == PUBLISH_ATTEMPTS:
                    raise
                logger.info(
                    "Threads has not caught up with container %s yet; retrying "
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
            token = self._token()
        except CredentialsMissing as exc:
            return VerifyResult(ok=False, detail=str(exc))

        async with build_client() as client:
            try:
                me = await self._call(
                    client,
                    "GET",
                    f"/v1.0/{self._user()}",
                    action="verification",
                    params={"fields": "id,username", "access_token": token},
                )
            except PlatformError as exc:
                return VerifyResult(ok=False, detail=exc.message)

        handle = me.get("username") or me.get("id") or "?"
        detail = f"Connected as @{handle}"
        if not settings.media_is_public:
            detail += (
                ". Text posts will work; image posts need PUBLIC_BASE_URL to be "
                "a public HTTPS address"
            )
        return VerifyResult(ok=True, detail=detail, account=handle)

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        self.validate(content, options)
        token = self._token()
        user = self._user()

        params: dict[str, Any] = {"text": self._compose_text(content), "access_token": token}
        images = list(content.image_paths)

        topic_tag = ((options or {}).get("topic_tag") or "").strip()
        if topic_tag:
            params["topic_tag"] = topic_tag

        async with build_client() as client:
            params.update(await self._media_params(client, user, token, images))

            created = await self._call(
                client, "POST", f"/v1.0/{user}/threads", action="post", params=params
            )
            container = self._container_id(created)

            # Text too, not only images: publishing the instant a container is
            # created is exactly where the "does not exist" race lives.
            await self._await_container(client, container)

            published = await self._publish(client, user, container, token)

            post_id = published.get("id")
            permalink = None
            if post_id:
                try:
                    details = await self._call(
                        client,
                        "GET",
                        f"/v1.0/{post_id}",
                        action="permalink lookup",
                        params={"fields": "permalink", "access_token": token},
                    )
                    permalink = details.get("permalink")
                except PlatformError:
                    # It is published; a missing link is not a failed post.
                    logger.info("Threads post %s published; permalink unavailable", post_id)

        return PostResult(
            external_id=str(post_id) if post_id else None,
            url=permalink,
            http_status=200,
            response={"id": post_id, "container": container},
        )

    async def _media_params(
        self, client: httpx.AsyncClient, user: str, token: str, images: list[Path]
    ) -> dict[str, Any]:
        """The container fields that carry ``images``: one photo is an IMAGE
        container, several a carousel whose children are made and polled first,
        none a TEXT post. Shared by a post and by a reply in a thread."""
        if not images:
            return {"media_type": "TEXT"}
        if len(images) == 1:
            return {"media_type": "IMAGE", "image_url": public_url_for(images[0])}
        # One container per image first; the carousel then names them. Each is
        # polled before the parent can refer to it.
        children = []
        for image in images:
            child = await self._call(
                client,
                "POST",
                f"/v1.0/{user}/threads",
                action="carousel item",
                params={
                    "media_type": "IMAGE",
                    "image_url": public_url_for(image),
                    "is_carousel_item": "true",
                    "access_token": token,
                },
            )
            children.append(self._container_id(child))
        for child_id in children:
            await self._await_container(client, child_id)
        return {"media_type": "CAROUSEL", "children": ",".join(children)}

    def _require_public_images(self, images: list[Path]) -> None:
        """What ``validate`` asks of a post's photos, for a reply's."""
        if not images:
            return
        if len(images) > MAX_CAROUSEL_ITEMS:
            raise PlatformError(
                f"Threads carousels hold at most {MAX_CAROUSEL_ITEMS} images; "
                f"this post has {len(images)}.",
                invalid_content=True,
            )
        if not settings.media_is_public:
            raise PlatformError(
                "Threads fetches images from a public HTTPS address, and "
                f"PUBLIC_BASE_URL ({settings.public_base_url}) is not one Meta can "
                "reach. Image posts to Threads work from the droplet.",
                invalid_content=True,
            )
        for path in images:
            if public_url_for(path) is None:
                raise PlatformError(
                    "Threads can only post an image post's public copy -- other "
                    "images are not served publicly, so Meta could not fetch them.",
                    invalid_content=True,
                )

    async def add_link_comment(self, result: PostResult, link: str) -> str | None:
        """The link as the account's own first reply to its post.

        A reply is a post of its own with ``reply_to_id``: the same create,
        poll, publish cycle, and the same "does not exist" lag to ride out.
        Needs ``threads_manage_replies`` on the token.
        """
        if not result.external_id:
            raise PlatformError("Threads returned no post id to reply to.")
        token = self._token()
        user = self._user()
        async with build_client() as client:
            created = await self._call(
                client,
                "POST",
                f"/v1.0/{user}/threads",
                action="link reply",
                params={
                    "media_type": "TEXT",
                    "text": link,
                    "reply_to_id": result.external_id,
                    "access_token": token,
                },
            )
            container = self._container_id(created)
            await self._await_container(client, container)
            published = await self._publish(client, user, container, token)
        reply_id = published.get("id")
        return str(reply_id) if reply_id else None

    async def post_reply(
        self,
        root: PostResult,
        parent: PostResult,
        text: str,
        options: dict[str, Any] | None = None,
        images: list[Path] | None = None,
    ) -> PostResult:
        """A reply to ``parent``: the same create, poll, publish cycle as a post.

        Carries this post's own photos and, when it has one, its own topic tag
        -- a thread's posts can each sit under a different Threads topic. Needs
        ``threads_manage_replies`` on the token, like the link comment.
        """
        if not parent.external_id:
            raise PlatformError("Threads: a post in this thread has no recorded id to reply to.")
        token = self._token()
        user = self._user()
        images = list(images or [])
        self._require_public_images(images)
        topic_tag = ((options or {}).get("topic_tag") or "").strip()
        async with build_client() as client:
            params = {
                "text": text,
                "reply_to_id": parent.external_id,
                "access_token": token,
                **await self._media_params(client, user, token, images),
            }
            try:
                created = await self._call(
                    client, "POST", f"/v1.0/{user}/threads", action="thread reply",
                    params={**params, "topic_tag": topic_tag} if topic_tag else params,
                )
            except PlatformError as exc:
                # Whether Threads takes a topic on a reply is not something this
                # could be checked against; if it refuses one, the reply goes
                # out without rather than stopping the thread over a tag.
                if not (topic_tag and exc.invalid_content):
                    raise
                logger.info("Threads refused a topic on a reply (%s); sending it without", exc.message)
                created = await self._call(
                    client, "POST", f"/v1.0/{user}/threads", action="thread reply", params=params
                )
            container = self._container_id(created)
            await self._await_container(client, container)
            published = await self._publish(client, user, container, token)
        reply_id = published.get("id")
        return PostResult(
            external_id=str(reply_id) if reply_id else None,
            http_status=200,
            response={"id": reply_id, "container": container},
        )

    async def refresh_credentials(self) -> dict[str, Any] | None:
        """Swap the token for a fresh 60-day one. Meta allows it once it is a day old."""
        async with build_client() as client:
            renewed = await self._call(
                client,
                "GET",
                "/refresh_access_token",
                action="token refresh",
                params={"grant_type": "th_refresh_token", "access_token": self._token()},
            )

        token = renewed.get("access_token")
        if not token:
            raise PlatformError(
                "Threads answered the token refresh without a token.", response=renewed
            )
        return {"access_token": token, "expires_in": renewed.get("expires_in")}

    # --- Numbers, and the account's own posts -------------------------------
    # Every Threads number is an insight: views, likes, replies, reposts and
    # quotes all need threads_manage_insights.

    supports_metrics = True
    metrics_permission = "threads_manage_insights"

    async def fetch_followers(self) -> int | None:
        # Unverified against a real account: followers_count is a lifetime
        # account insight, answered as {"total_value": {"value": n}}.
        user = (self.credentials.get("user_id") or "").strip() or "me"
        async with build_client() as client:
            data = await graph_get(
                client, f"/v1.0/{user}/threads_insights",
                {"access_token": self._token(), "metric": "followers_count"},
                platform=self.display_name, action="reading the account",
            )
        for item in data.get("data") or []:
            if item.get("name") == "followers_count":
                return as_int((item.get("total_value") or {}).get("value"))
        return None

    async def fetch_metrics(self, external_id: str) -> Metrics:
        auth = {"access_token": self._token()}
        async with build_client() as client:
            await graph_get(
                client, f"/v1.0/{external_id}", {**auth, "fields": "id"},
                platform=self.display_name, action="reading a post",
            )
            insights, missing = await graph_insights(
                client, f"/v1.0/{external_id}/insights",
                {**auth, "metric": "views,likes,replies,reposts,quotes,shares"},
                platform=self.display_name, permission="threads_manage_insights",
            )
        if missing and "permission" in missing:
            # Every Threads number is an insight, so say so -- but only for a
            # permission; a metric Meta refused keeps its own note.
            missing = "all Threads numbers need the threads_manage_insights permission"
        return Metrics(
            likes=insights.get("likes"),
            replies=insights.get("replies"),
            reposts=insights.get("reposts"),
            quotes=insights.get("quotes"),
            views=insights.get("views"),
            extra={"shares": insights["shares"]} if "shares" in insights else {},
            missing=missing,
        )

    async def list_recent(self, since: datetime, max_pages: int = MAX_PAGES) -> list[RemotePost]:
        user = (self.credentials.get("user_id") or "").strip() or "me"
        params = {"access_token": self._token(), "fields": "id,text,timestamp,permalink,media_type,is_reply",
                  "since": int(since.replace(tzinfo=UTC).timestamp()), "limit": 100}
        found: list[RemotePost] = []
        async with build_client() as client:
            for _ in range(max_pages):
                data = await self._call(client, "GET", f"/v1.0/{user}/threads", action="listing posts", params=params)
                for row in data.get("data") or []:
                    if row.get("media_type") == "REPOST_FACADE" or row.get("is_reply"):
                        continue  # a repost of someone else's, or a reply
                    found.append(RemotePost(
                        external_id=str(row.get("id")), posted_at=parse_time(row.get("timestamp")),
                        text=row.get("text"), url=row.get("permalink"),
                    ))
                after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
                if not after or not (data.get("paging") or {}).get("next"):
                    break
                params = {**params, "after": after}
        return found

    # Every reply at every depth (Meta's flattened "conversation"). Needs
    # threads_read_replies; unverified against a real account, like the rest.
    supports_comments = True
    comments_permission = "threads_read_replies"

    async def list_comments(self, external_id: str) -> list[RemoteComment]:
        params = {"access_token": self._token(), "reverse": "true", "limit": 100,
                  "fields": "id,text,timestamp,username,replied_to,is_reply_owned_by_me,like_count"}
        found: list[RemoteComment] = []
        async with build_client() as client:
            while len(found) < MAX_COMMENTS:
                data = await graph_get(client, f"/v1.0/{external_id}/conversation", params, platform=self.display_name,
                                       action="reading the replies")
                for row in data.get("data") or []:
                    parent = (row.get("replied_to") or {}).get("id")
                    found.append(RemoteComment(
                        external_id=str(row.get("id")), text=row.get("text"), posted_at=parse_time(row.get("timestamp")),
                        author_handle=row.get("username"), likes=as_int(row.get("like_count")),
                        parent_external_id=None if parent in (None, external_id) else str(parent),
                        own=bool(row.get("is_reply_owned_by_me")),
                    ))
                after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
                if not after or not (data.get("paging") or {}).get("next"):
                    break
                params = {**params, "after": after}
        return found[:MAX_COMMENTS]


async def exchange_for_long_lived(
    client: httpx.AsyncClient, *, app_secret: str, short_token: str
) -> dict[str, Any]:
    """Turn the one-hour token the dashboard generates into a 60-day one."""
    try:
        response = await client.get(
            "/access_token",
            params={
                "grant_type": "th_exchange_token",
                "client_secret": app_secret,
                "access_token": short_token,
            },
        )
    except httpx.RequestError as exc:
        raise network_error(exc, platform="Threads", action="exchange the token") from exc
    if response.status_code != 200:
        raise graph_error(response, platform="Threads", action="token exchange")
    return response.json()
