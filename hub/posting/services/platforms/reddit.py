"""Reddit adapter.

Uses a **script**-type app (https://www.reddit.com/prefs/apps), which
authenticates as one account with a username and password -- no OAuth
round-trip to host.

Reddit is the one platform here that needs a per-post target: a submission
without a subreddit is meaningless. That is why ``scheduled_posts.platforms``
stores per-platform options rather than a bare list.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.posting.services.platforms.base import (
    CredentialsMissing,
    Metrics,
    PlatformAdapter,
    PlatformError,
    PlatformField,
    PostContent,
    PostGone,
    PostResult,
    RemotePost,
    VerifyResult,
    maybe_published,
)
from hub.posting.services.platforms.metrics_http import as_int, parse_time

logger = logging.getLogger(__name__)

# Reddit titles are capped at 300 characters.
MAX_TITLE_LENGTH = 300
# Self-post bodies are capped at 40,000.
MAX_BODY_LENGTH = 40_000


class RedditAdapter(PlatformAdapter):
    name = "reddit"
    display_name = "Reddit"
    max_text_length = MAX_BODY_LENGTH
    supports_images = True
    #: One image per submission; a gallery only works in subreddits that allow it.
    max_images = 1
    text_with_images = False
    #: Reddit has no hashtags; the title and subreddit do that job.
    uses_hashtags = False
    requires_headline = True

    credential_fields = (
        PlatformField(
            key="client_id",
            label="Client ID",
            secret=False,
            placeholder="14 characters",
            help_text="From reddit.com/prefs/apps, under the app name.",
        ),
        PlatformField(
            key="client_secret",
            label="Client secret",
            secret=True,
            help_text="The 'secret' field of your script app.",
        ),
        PlatformField(
            key="username",
            label="Reddit username",
            secret=False,
            placeholder="your_username",
            help_text="Without the u/ prefix.",
        ),
        PlatformField(
            key="password",
            label="Reddit password",
            secret=True,
            help_text=(
                "Script apps authenticate with the account password. If the "
                "account has 2FA on, append the current code as "
                "password:123456 -- which expires, so a dedicated posting "
                "account without 2FA is easier to automate."
            ),
        ),
        PlatformField(
            key="user_agent",
            label="User agent",
            secret=False,
            required=False,
            placeholder="social-posting/0.1 by u/your_username",
            help_text="Reddit asks for a descriptive user agent. One is generated if blank.",
        ),
    )

    post_option_fields = (
        PlatformField(
            key="subreddit",
            label="Subreddit",
            required=True,
            placeholder="test",
            help_text="Without the r/ prefix.",
        ),
        PlatformField(
            key="flair_id",
            label="Flair ID",
            required=False,
            help_text="Only needed where the subreddit requires post flair.",
        ),
    )

    notes = (
        "Needs a title and a target subreddit. New or low-karma accounts are "
        "rate limited to roughly one post every 10 minutes."
    )

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        super().validate(content, options)
        options = options or {}

        if not (options.get("subreddit") or "").strip():
            raise PlatformError(
                "Reddit needs a target subreddit for this post.",
                invalid_content=True,
            )

        title = (content.headline or "").strip()
        if len(title) > MAX_TITLE_LENGTH:
            raise PlatformError(
                f"Reddit titles are capped at {MAX_TITLE_LENGTH} characters; "
                f"this one is {len(title)}.",
                invalid_content=True,
            )

        if len(content.image_paths) > 1:
            raise PlatformError(
                "This adapter posts one image per Reddit submission; "
                f"got {len(content.image_paths)}.",
                invalid_content=True,
            )

    # --- Internals ---

    def _user_agent(self) -> str:
        configured = (self.credentials.get("user_agent") or "").strip()
        if configured:
            return configured
        username = self.credentials.get("username") or "unknown"
        return f"social-posting/0.1 by u/{username}"

    def _reddit(self):
        """Build an asyncpraw client. Caller must close it."""
        import asyncpraw

        missing = [
            key
            for key in ("client_id", "client_secret", "username", "password")
            if not self.credentials.get(key)
        ]
        if missing:
            raise CredentialsMissing("Reddit")

        return asyncpraw.Reddit(
            client_id=self.credentials["client_id"],
            client_secret=self.credentials["client_secret"],
            username=self.credentials["username"],
            password=self.credentials["password"],
            user_agent=self._user_agent(),
            check_for_async=False,
        )

    @staticmethod
    def _classify(exc: Exception, *, publishes: bool = False) -> PlatformError:
        """Turn an asyncpraw exception into a PlatformError with the right flags.

        Decided by exception type, HTTP status and Reddit's own error codes
        (``RedditAPIException.items[].error_type``), never by the message: the
        old substring test missed ``SUBREDDIT_NOEXIST`` ("nonexistent" is not in
        it), ``SUBMIT_VALIDATION_FLAIR_REQUIRED`` and plain 400/404s, and each
        of those was retried three times. ``publishes`` marks the submit itself,
        where an answer lost after sending may mean the post went up.
        """
        import aiohttp
        from asyncpraw.exceptions import (
            ClientException,
            MediaPostFailed,
            RedditAPIException,
            WebSocketException,
        )
        from asyncprawcore.exceptions import (
            OAuthException,
            RequestException,
            ResponseException,
        )

        message = str(exc) or type(exc).__name__

        if isinstance(exc, RedditAPIException):
            codes = [item.error_type for item in exc.items]
            if "RATELIMIT" in codes:
                # "you are doing that too much": Reddit's own rate limit.
                return PlatformError(
                    f"Reddit rate limited this post: {message}",
                    retryable=True,
                    rate_limited=True,
                    response=codes,
                )
            # Every other API error is Reddit judging this submission: no such
            # subreddit, flair required, text posts not allowed, too long...
            return PlatformError(
                f"Reddit rejected the content: {message}",
                retryable=False,
                invalid_content=True,
                response=codes,
            )

        if isinstance(exc, MediaPostFailed):
            return PlatformError(
                "Reddit could not process the image.",
                retryable=False,
                invalid_content=True,
                response=message,
            )

        if isinstance(exc, WebSocketException):
            # submit_image creates the post first and then waits on a
            # websocket for its address; asyncpraw itself says the post "may
            # still have been created".
            return maybe_published("Reddit", "image post", message)

        if isinstance(exc, OAuthException):
            return PlatformError(
                f"Reddit rejected the credentials: {message}. Check the client "
                "ID, secret, username and password, and that the app is of "
                "type 'script'.",
                http_status=401,
                retryable=False,
                response=message,
            )

        if isinstance(exc, ResponseException):
            status = getattr(exc.response, "status", None)
            if status == 429:
                return PlatformError(
                    f"Reddit rate limited this post: {message}",
                    http_status=429,
                    retryable=True,
                    rate_limited=True,
                    response=message,
                )
            if status == 403:
                return PlatformError(
                    f"Reddit refused this submission: {message}. The account may be "
                    "banned from the subreddit, or the subreddit may require flair "
                    "or a minimum karma.",
                    http_status=403,
                    retryable=False,
                    response=message,
                )
            if status is not None and status >= 500:
                return PlatformError(
                    f"Reddit error: {message}", http_status=status, retryable=True, response=message
                )
            return PlatformError(
                f"Reddit refused this request: {message}",
                http_status=status,
                retryable=False,
                response=message,
            )

        if isinstance(exc, RequestException):
            original = getattr(exc, "original_exception", None)
            if publishes and not isinstance(original, aiohttp.ClientConnectorError):
                # A connection that opened and then failed or timed out: the
                # submit may have been received.
                return maybe_published("Reddit", "post", type(original).__name__)
            return PlatformError(
                f"Could not reach Reddit: {message}", retryable=True, response=message
            )

        if isinstance(exc, ClientException):
            # asyncpraw refusing the request before sending it.
            return PlatformError(
                f"Reddit cannot take this post: {message}",
                retryable=False,
                invalid_content=True,
                response=message,
            )

        return PlatformError(f"Reddit error: {message}", retryable=True, response=message)

    # --- Interface ---

    async def verify(self) -> VerifyResult:
        try:
            reddit = self._reddit()
        except CredentialsMissing as exc:
            return VerifyResult(ok=False, detail=str(exc))

        try:
            me = await reddit.user.me()
            if me is None:
                return VerifyResult(
                    ok=False,
                    detail=(
                        "Reddit accepted the app credentials but returned no "
                        "user. Confirm the app type is 'script' and that the "
                        "username and password are for the same account."
                    ),
                )
            karma = getattr(me, "link_karma", None)
            detail = f"Connected as u/{me.name}"
            if karma is not None:
                detail += f" ({karma} post karma)"
            return VerifyResult(ok=True, detail=detail, account=str(me.name))
        except Exception as exc:
            return VerifyResult(ok=False, detail=self._classify(exc).message)
        finally:
            await reddit.close()

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        self.validate(content, options)
        options = options or {}

        subreddit_name = options["subreddit"].strip().lstrip("/")
        if subreddit_name.lower().startswith("r/"):
            subreddit_name = subreddit_name[2:]

        flair_id = (options.get("flair_id") or "").strip() or None
        title = (content.headline or "").strip()

        reddit = self._reddit()
        try:
            subreddit = await reddit.subreddit(subreddit_name, fetch=False)

            if content.has_images():
                submission = await subreddit.submit_image(
                    title=title,
                    image_path=str(Path(content.image_paths[0])),
                    flair_id=flair_id,
                    timeout=30,
                )
            else:
                submission = await subreddit.submit(
                    title=title,
                    selftext=content.text or "",
                    flair_id=flair_id,
                )

            permalink = getattr(submission, "permalink", None)
            url = f"https://www.reddit.com{permalink}" if permalink else None

            return PostResult(
                external_id=getattr(submission, "id", None),
                url=url,
                http_status=200,
                response={
                    "id": getattr(submission, "id", None),
                    "permalink": permalink,
                    "subreddit": subreddit_name,
                },
            )
        except Exception as exc:
            raise self._classify(exc, publishes=True) from exc
        finally:
            await reddit.close()

    # --- Numbers, and the account's own posts ------------------------------
    # Reddit has no likes: a post's score is upvotes minus downvotes, so it
    # goes in ``likes`` with the upvote ratio beside it in ``extra``.

    supports_metrics = True

    async def fetch_metrics(self, external_id: str) -> Metrics:
        reddit = self._reddit()
        try:
            submission = await reddit.submission(id=_bare_id(external_id))
            removed = getattr(submission, "removed_by_category", None)
            if removed or getattr(submission, "author", None) is None:
                raise PostGone(external_id)
            return Metrics(
                likes=as_int(getattr(submission, "score", None)),
                replies=as_int(getattr(submission, "num_comments", None)),
                extra={"upvote_ratio": getattr(submission, "upvote_ratio", None)},
            )
        except PostGone:
            raise
        except Exception as exc:
            if _is_not_found(exc):
                raise PostGone(external_id) from exc
            raise self._classify(exc) from exc
        finally:
            await reddit.close()

    async def list_recent(self, since: datetime, max_pages: int = 5) -> list[RemotePost]:
        reddit = self._reddit()
        found: list[RemotePost] = []
        try:
            me = await reddit.user.me()
            async for submission in me.submissions.new(limit=100 if max_pages <= 5 else 1000):  # Reddit lists 1,000 at most
                when = parse_time(getattr(submission, "created_utc", None))
                if when is not None and when < since:
                    break
                found.append(RemotePost(
                    external_id=str(submission.id),
                    posted_at=when,
                    text="\n\n".join(p for p in (getattr(submission, "title", ""), getattr(submission, "selftext", "")) if p),
                    url=f"https://www.reddit.com{getattr(submission, 'permalink', '')}" if getattr(submission, "permalink", None) else None,
                ))
        except Exception as exc:
            raise self._classify(exc) from exc
        finally:
            await reddit.close()
        return found


def _bare_id(external_id: str) -> str:
    """``t3_abc`` and ``abc`` are the same submission."""
    return external_id[3:] if external_id.startswith("t3_") else external_id


def _is_not_found(exc: Exception) -> bool:
    from asyncprawcore.exceptions import NotFound

    return isinstance(exc, NotFound)
