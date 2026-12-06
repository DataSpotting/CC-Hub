"""Facebook Page adapter (Graph API).

Posts to a Page, not a personal profile -- the API has not allowed posting to
profiles since 2018. Credentials are the Page id and a *Page* access token;
``scripts/meta_token.py`` turns the short-lived token Graph API Explorer hands
out into one that does not expire, which is the step people usually get wrong.

Unlike Instagram and Threads, Facebook accepts image bytes directly, so this
works from a machine Meta cannot reach -- no public URL needed.

No App Review is needed to post to a Page you administer: an app left in
Development mode can do that indefinitely.
"""

from __future__ import annotations

import json
import logging
import mimetypes
from datetime import UTC, datetime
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
    network_error,
)
from hub.posting.services.platforms.metrics_http import MAX_PAGES, as_int, parse_time

logger = logging.getLogger(__name__)

API_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"
#: Facebook's own cap on a post's text.
MAX_CHARACTERS = 63_206
#: attached_media takes more, but a card post is one image and ten is plenty.
MAX_IMAGES = 10


def build_client() -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport."""
    return httpx.AsyncClient(base_url=API_BASE, timeout=TIMEOUT)


class FacebookAdapter(PlatformAdapter):
    name = "facebook"
    display_name = "Facebook Page"
    max_text_length = MAX_CHARACTERS
    supports_images = True
    max_images = MAX_IMAGES
    supports_gif = True
    requires_headline = False
    supports_link_comment = True
    link_in_comment_default = True

    credential_fields = (
        PlatformField(
            key="page_id",
            label="Page ID",
            placeholder="123456789012345",
            help_text=(
                "Printed by scripts/meta_token.py, or on the Page under "
                "About -> Page transparency."
            ),
        ),
        PlatformField(
            key="page_access_token",
            label="Page access token",
            secret=True,
            help_text=(
                "A Page token, not a user token. Run scripts/meta_token.py to "
                "get one that does not expire -- a token copied straight from "
                "Graph API Explorer lasts about an hour."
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

    notes = (
        "Posts to a Page you manage. Uploads images directly, so it works "
        "without a public URL. No App Review needed for your own Page."
    )

    # --- Internals ---

    def _auth(self) -> dict[str, str]:
        token = self.credentials.get("page_access_token")
        if not token or not self.credentials.get("page_id"):
            raise CredentialsMissing(self.display_name)
        params = {"access_token": str(token)}
        secret = self.credentials.get("app_secret")
        if secret:
            params["appsecret_proof"] = appsecret_proof(str(secret), str(token))
        return params

    def _page(self) -> str:
        return str(self.credentials["page_id"]).strip()

    def _compose_text(self, content: PostContent, *, with_link: bool) -> str:
        """The post text, carrying the link inline where there is no link field.

        A text post has its own ``link`` parameter, which also builds the
        preview card; a photo post does not, so there the link goes in the
        caption or it would simply be lost.
        """
        text = (content.text or "").strip()
        if with_link and content.link and content.link not in text:
            text = f"{text}\n\n{content.link}".strip()
        return text

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        super().validate(content, options)
        if len(content.image_paths) > MAX_IMAGES:
            raise PlatformError(
                f"Facebook posts here take at most {MAX_IMAGES} images; this one "
                f"has {len(content.image_paths)}.",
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
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await client.request(
                method, path, data=data, files=files, params=params
            )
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

    async def _upload_photo(
        self,
        client: httpx.AsyncClient,
        path: Path,
        *,
        caption: str | None,
        published: bool,
    ) -> dict[str, Any]:
        mime = mimetypes.guess_type(path.name)[0] or "image/png"
        data: dict[str, Any] = {**self._auth(), "published": "true" if published else "false"}
        if caption:
            data["caption"] = caption
        return await self._call(
            client,
            "POST",
            f"/{self._page()}/photos",
            action="image upload",
            # Published, the upload *is* the post.
            publishes=published,
            data=data,
            files={"source": (path.name, path.read_bytes(), mime)},
        )

    # --- Interface ---

    async def verify(self) -> VerifyResult:
        try:
            auth = self._auth()
        except CredentialsMissing as exc:
            return VerifyResult(ok=False, detail=str(exc))

        async with build_client() as client:
            try:
                page = await self._call(
                    client,
                    "GET",
                    f"/{self._page()}",
                    action="verification",
                    params={**auth, "fields": "name,followers_count"},
                )
            except PlatformError as exc:
                return VerifyResult(ok=False, detail=exc.message)
            can_comment = await self._can_comment(client, auth)

        name = page.get("name") or self._page()
        detail = f"Connected to the Page {name!r}"
        if page.get("followers_count") is not None:
            detail += f" ({page['followers_count']} followers)"
        if can_comment is False:
            detail += (
                ". This token lacks pages_manage_engagement, so a post whose link "
                "goes in the first comment will go out without its link -- "
                "regenerate the token with that permission ticked"
            )
        return VerifyResult(ok=True, detail=detail, account=name)

    async def _can_comment(
        self, client: httpx.AsyncClient, auth: dict[str, str]
    ) -> bool | None:
        """Whether the token can post the link comment. None when it cannot tell.

        Best effort, for the Test connection message only: a failure to ask is
        not a failure to connect.
        """
        try:
            granted = await self._call(
                client, "GET", "/me/permissions", action="permission check", params=auth
            )
        except Exception:
            return None
        rows = granted.get("data")
        if not isinstance(rows, list) or not rows:
            return None
        return any(
            row.get("permission") == "pages_manage_engagement"
            and row.get("status") == "granted"
            for row in rows
            if isinstance(row, dict)
        )

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        self.validate(content, options)
        paths = [Path(p) for p in content.image_paths]
        text = self._compose_text(content, with_link=bool(paths))

        async with build_client() as client:
            if len(paths) == 1:
                # One image: a single published photo post, caption and all.
                result = await self._upload_photo(
                    client, paths[0], caption=text or None, published=True
                )
                post_id = result.get("post_id") or result.get("id")

            elif paths:
                # Several: upload each unpublished, then one feed post that
                # attaches them all -- otherwise each would be its own post.
                ids = [
                    (await self._upload_photo(client, p, caption=None, published=False))["id"]
                    for p in paths
                ]
                data: dict[str, Any] = {**self._auth(), "message": text}
                for index, media_id in enumerate(ids):
                    data[f"attached_media[{index}]"] = json.dumps({"media_fbid": media_id})
                result = await self._call(
                    client, "POST", f"/{self._page()}/feed", action="post", data=data,
                    publishes=True,
                )
                post_id = result.get("id")

            else:
                data = {**self._auth(), "message": text}
                if content.link:
                    data["link"] = content.link
                result = await self._call(
                    client, "POST", f"/{self._page()}/feed", action="post", data=data,
                    publishes=True,
                )
                post_id = result.get("id")

        return PostResult(
            external_id=str(post_id) if post_id else None,
            url=f"https://www.facebook.com/{post_id}" if post_id else None,
            http_status=200,
            response={"id": post_id},
        )

    async def add_link_comment(self, result: PostResult, link: str) -> str | None:
        """The link as the Page's own first comment on its post.

        Needs ``pages_manage_engagement`` on the Page token, on top of what
        posting needs. Without it Graph answers a permissions error, which the
        poster records as a note -- the post itself is already live.
        """
        if not result.external_id:
            raise PlatformError("Facebook returned no post id to comment on.")
        async with build_client() as client:
            created = await self._call(
                client,
                "POST",
                f"/{result.external_id}/comments",
                action="link comment",
                data={**self._auth(), "message": link},
            )
        comment_id = created.get("id")
        return str(comment_id) if comment_id else None


# --- Getting a token that lasts ---

    # --- Numbers, and the Page's own posts ----------------------------------
    # Reactions, comments and shares need pages_read_engagement; views and
    # reach are insights and need read_insights besides. Without the second
    # the first still count.

    supports_metrics = True
    metrics_permission = "pages_read_engagement and read_insights"

    async def check_token(self):
        # A Page token from a long-lived user token often never expires -- but
        # not always: Meta gave the operator's one a date, and nothing here
        # renews Page tokens. So ask, rather than assume.
        async with build_client() as client:
            return await debug_token(client, self._auth(), platform=self.display_name)

    async def fetch_followers(self) -> int | None:
        async with build_client() as client:
            page = await graph_get(
                client, f"/{self._page()}", {**self._auth(), "fields": "followers_count"},
                platform=self.display_name, action="reading the Page",
            )
        return as_int(page.get("followers_count"))

    async def fetch_metrics(self, external_id: str) -> Metrics:
        auth = self._auth()
        async with build_client() as client:
            post = await graph_get(
                client, f"/{external_id}",
                {**auth, "fields": "reactions.summary(total_count).limit(0),comments.summary(total_count).limit(0),shares"},
                platform=self.display_name, action="reading a post",
                # A deleted post comes back as code 10, like a token problem.
                account_path=f"/{self._page()}",
            )
            insights, missing = await graph_insights(
                client, f"/{external_id}/insights",
                # Meta retired post_impressions and post_impressions_unique for
                # every API version (November 2025, then June 2026) and answers
                # them with "invalid metric"; these are the replacements. Media
                # views count a post shown on screen, not delivered to a feed,
                # so they read lower than impressions did.
                {**auth, "metric": "post_media_view,post_total_media_view_unique"},
                platform=self.display_name, permission="read_insights",
            )
        return Metrics(
            likes=as_int(((post.get("reactions") or {}).get("summary") or {}).get("total_count")),
            replies=as_int(((post.get("comments") or {}).get("summary") or {}).get("total_count")),
            reposts=as_int((post.get("shares") or {}).get("count")) or 0,
            views=insights.get("post_media_view"),
            extra={"reach": insights["post_total_media_view_unique"]}
            if "post_total_media_view_unique" in insights else {},
            missing=missing,
        )

    async def list_recent(self, since: datetime, max_pages: int = MAX_PAGES) -> list[RemotePost]:
        auth = self._auth()
        params = {**auth, "fields": "id,message,created_time,permalink_url",
                  "since": int(since.replace(tzinfo=UTC).timestamp()), "limit": 100}
        found: list[RemotePost] = []
        async with build_client() as client:
            path = f"/{self._page()}/posts"
            for _ in range(max_pages):
                data = await self._call(client, "GET", path, action="listing posts", params=params)
                for row in data.get("data") or []:
                    found.append(RemotePost(
                        external_id=str(row.get("id")), posted_at=parse_time(row.get("created_time")),
                        text=row.get("message"), url=row.get("permalink_url"),
                    ))
                after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
                if not after or not (data.get("paging") or {}).get("next"):
                    break
                params = {**params, "after": after}
        return found

    # Comments on a Page post: Meta wants pages_read_engagement with
    # pages_read_user_content to say who wrote one (to confirm on a real Page).
    supports_comments = True
    comments_permission = "pages_read_engagement and pages_read_user_content"

    async def list_comments(self, external_id: str) -> list[RemoteComment]:
        params = {**self._auth(), "filter": "stream", "order": "reverse_chronological", "limit": 100,
                  "fields": "id,message,created_time,from,like_count,parent{id}"}
        found: list[RemoteComment] = []
        page_id = self._page()
        async with build_client() as client:
            while len(found) < MAX_COMMENTS:
                data = await graph_get(client, f"/{external_id}/comments", params, platform=self.display_name,
                                       action="reading the comments", account_path=f"/{page_id}")
                for row in data.get("data") or []:
                    author = row.get("from") or {}
                    found.append(RemoteComment(
                        external_id=str(row.get("id")), text=row.get("message"), posted_at=parse_time(row.get("created_time")),
                        author_handle=author.get("id"), author_name=author.get("name"),
                        parent_external_id=(row.get("parent") or {}).get("id"), likes=as_int(row.get("like_count")),
                        own=str(author.get("id") or "") == page_id,
                    ))
                after = ((data.get("paging") or {}).get("cursors") or {}).get("after")
                if not after or not (data.get("paging") or {}).get("next"):
                    break
                params = {**params, "after": after}
        return found[:MAX_COMMENTS]


async def page_tokens(
    client: httpx.AsyncClient, *, app_id: str, app_secret: str, user_token: str
) -> list[dict[str, Any]]:
    """Exchange a short-lived user token for each Page's non-expiring token.

    Graph API Explorer hands out a user token that dies in about an hour, and
    a Page token taken from it dies with it. Exchanged for a long-lived user
    token first, the Page tokens derived from that one do not expire -- which
    is what an unattended poster needs.

    Returns one dict per Page the user manages: id, name, access_token, and
    ``expires`` ("never", or a timestamp if Meta says otherwise).
    """
    try:
        exchanged = await client.get(
            "/oauth/access_token",
            params={
                "grant_type": "fb_exchange_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "fb_exchange_token": user_token,
            },
        )
    except httpx.RequestError as exc:
        raise network_error(exc, platform="Facebook", action="exchange the token") from exc
    if exchanged.status_code != 200:
        raise graph_error(exchanged, platform="Facebook", action="token exchange")
    long_lived = exchanged.json()["access_token"]

    accounts = await client.get(
        "/me/accounts",
        params={"access_token": long_lived, "fields": "id,name,access_token"},
    )
    if accounts.status_code != 200:
        raise graph_error(accounts, platform="Facebook", action="Page lookup")

    pages = []
    for page in accounts.json().get("data", []):
        check = await client.get(
            "/debug_token",
            params={
                "input_token": page["access_token"],
                # An app token is just "id|secret"; nothing to fetch.
                "access_token": f"{app_id}|{app_secret}",
            },
        )
        expires_at = 0
        if check.status_code == 200:
            expires_at = check.json().get("data", {}).get("expires_at", 0)
        pages.append(
            {
                "id": page["id"],
                "name": page.get("name", ""),
                "access_token": page["access_token"],
                "expires": "never" if not expires_at else str(expires_at),
            }
        )
    return pages
