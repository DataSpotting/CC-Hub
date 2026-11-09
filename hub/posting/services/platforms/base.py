"""The contract every platform adapter implements.

The scheduler and the posting service only ever talk to this interface, so
adding X, Threads, Instagram, TikTok or YouTube later means writing one new
module -- not touching the scheduler, the UI, or the database.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx


class PlatformError(Exception):
    """A platform rejected the post.

    Carries enough structure for post_log: whether retrying could plausibly
    help, the HTTP status, and the raw response.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retryable: bool = False,
        rate_limited: bool = False,
        invalid_content: bool = False,
        response: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.http_status = http_status
        self.retryable = retryable
        self.rate_limited = rate_limited
        self.invalid_content = invalid_content
        self.response = response

    @property
    def log_status(self) -> str:
        """Map onto the post_log status enum."""
        if self.rate_limited:
            return "rate_limited"
        if self.invalid_content:
            return "invalid_content"
        return "failed"


def maybe_published(platform: str, action: str, detail: object) -> PlatformError:
    """The request got to the platform but its answer did not get back.

    A timeout while waiting for the answer, a dropped connection, or a reply
    that cannot be read: the platform may well have published. Retrying would
    then post it twice -- the retry is a fresh request, and only Mastodon takes
    an idempotency key -- so this is never retried by itself. The operator
    checks the account and presses Retry if it really did not go out.
    """
    return PlatformError(
        f"{platform} did not answer the {action} ({detail}). It may have been "
        "published -- check the account, then use Retry if it is not there.",
        retryable=False,
        response=str(detail)[:300],
    )


#: Network errors that can come after the request reached the far end, so it
#: may have acted on it. A connection that never opened is not one of these.
SENT_THEN_LOST = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError)


class CredentialsMissing(PlatformError):
    """No usable credentials are stored for this platform."""

    def __init__(self, platform: str) -> None:
        super().__init__(
            f"No credentials stored for {platform}. Add them in Settings.",
            retryable=False,
        )
        self.platform = platform


@dataclass(slots=True)
class PostContent:
    """What to publish, before any platform-specific shaping."""

    text: str = ""
    # A title. Required by Reddit, ignored by platforms that have no concept of one.
    headline: str | None = None
    image_paths: list[Path] = field(default_factory=list)
    # Alt text applied to every image. Accessibility, and Bluesky surfaces it.
    image_alt: str | None = None
    link: str | None = None
    #: Every link the post carries, in order: ``link`` is the first. The text
    #: can say where each goes with ``[link 1]``, ``[link 2]``... (``[link]``
    #: is the first); posting_service puts the addresses in per platform.
    links: list[str] = field(default_factory=list)
    #: Hashtag candidates in priority order, without the "#". Not part of
    #: ``text``: each platform gets as many as fit under its own limit, decided
    #: per platform at send time (see services.hashtags).
    hashtags: list[str] = field(default_factory=list)
    #: A topic for platforms that have a field for one (Threads) instead of tags.
    topic: str | None = None
    #: A link to show as a preview card under the post rather than in its
    #: text (Bluesky). Set by posting_service when the link is placed.
    card_link: str | None = None
    #: A thread's parts as the operator wrote them. ``text`` is then all of
    #: them joined, which is what a platform without threads receives; one
    #: with threads gets them as a chain of replies (posting_service).
    thread: list[str] = field(default_factory=list)
    #: Add "1/5"-style numbering to each post of the thread.
    thread_numbered: bool = False
    #: Where a thread's link goes: False on the first post (as a card, comment
    #: or in its text, as for any post), True in the text of the last post.
    thread_link_last: bool = False
    #: Per part of ``thread``, aligned with it: the photos that part carries,
    #: its own hashtags and its own topic (Threads). Empty lists mean the
    #: thread has no per-post settings -- every photo then goes on the first
    #: post, as it always did, and the hashtags and topic are the post's.
    thread_images: list[list[Path]] = field(default_factory=list)
    thread_hashtags: list[list[str]] = field(default_factory=list)
    thread_topics: list[str] = field(default_factory=list)

    def has_images(self) -> bool:
        return bool(self.image_paths)


@dataclass(slots=True)
class PostResult:
    """A successful publish. Everything here lands in post_log."""

    external_id: str | None = None
    url: str | None = None
    http_status: int | None = 200
    response: Any = None


#: Most comments read for one post on one reading: enough for any post this account makes,
#: and a cap on what one viral post can cost in calls.
MAX_COMMENTS = 200


@dataclass(slots=True)
class Metrics:
    """A post's numbers at one moment. None is "this platform does not say",
    never zero: a Bluesky post has no view count, which is not 0 views."""

    likes: int | None = None
    #: Reposts, boosts, shares.
    reposts: int | None = None
    #: Replies, comments.
    replies: int | None = None
    quotes: int | None = None
    views: int | None = None
    saves: int | None = None
    #: Anything else the platform reports (Reddit's upvote ratio, reach).
    extra: dict[str, Any] = field(default_factory=dict)
    #: Numbers that could not be read, and why -- usually a missing permission.
    missing: str | None = None


@dataclass(slots=True)
class RemotePost:
    """A post found on the account itself."""

    external_id: str
    posted_at: datetime | None = None
    text: str | None = None
    url: str | None = None


@dataclass(slots=True)
class RemoteComment:
    """A comment or reply under one of the account's posts, as the platform shows it.

    ``own`` is the account answering (a thread's next post, a link comment, a reply to a
    commenter): kept, but never counted as what others said."""

    external_id: str
    text: str | None = None
    posted_at: datetime | None = None
    author_handle: str | None = None
    author_name: str | None = None
    #: The comment it answers; None for one under the post itself.
    parent_external_id: str | None = None
    likes: int | None = None
    own: bool = False


@dataclass(slots=True)
class TokenCheck:
    """What the platform itself says about a token right now.

    ``expires_at`` None means it never expires. ``data_access_expires_at`` is
    Meta's separate deadline after which the token may no longer read.
    """

    valid: bool
    expires_at: datetime | None = None
    data_access_expires_at: datetime | None = None
    reason: str | None = None


class PostGone(Exception):
    """The platform says this post does not exist (deleted, or removed)."""


@dataclass(slots=True)
class VerifyResult:
    """Outcome of a Test connection click."""

    ok: bool
    detail: str
    account: str | None = None


@dataclass(slots=True)
class PlatformField:
    """One credential input, for rendering the Settings form.

    ``secret`` fields are Fernet-encrypted and never echoed back to the browser.
    """

    key: str
    label: str
    secret: bool = False
    required: bool = True
    placeholder: str = ""
    help_text: str = ""


class PlatformAdapter(ABC):
    """Base class for every platform."""

    #: Stable key used in the platforms JSON, the credentials table and URLs.
    name: str = ""
    #: Human-readable name for the UI.
    display_name: str = ""
    #: Hard character cap, or None if the platform has no meaningful one.
    max_text_length: int | None = None
    supports_images: bool = False
    #: Whether hashtags belong at the end of this platform's text. False where
    #: they do nothing (Reddit) or where the platform has its own mechanism.
    uses_hashtags: bool = True
    #: The per-post option a ``PostContent.topic`` fills, when blank (Threads).
    topic_option: str | None = None
    #: Whether this platform can carry a post's link as a first comment/reply
    #: instead of in the text (``add_link_comment``).
    supports_link_comment: bool = False
    #: Whether a thread goes out here as a chain of replies (``post_reply``).
    #: Elsewhere a thread is sent as one post with its parts joined.
    supports_threads: bool = False
    #: A thread here must not carry a link in its first post (Threads: link
    #: posts are reported to be ranked down); placing one there is refused.
    no_link_in_first_post: bool = False
    #: Where a post's link goes when the post does not say: in a first comment
    #: (True) or in the text. Meta platforms are reported to rank link posts
    #: down, and Facebook has tested capping link posts for Pages -- links in
    #: comments are not capped. A per-post ``link_placement`` option overrides.
    link_in_comment_default: bool = False
    #: Whether this platform can carry the link as a preview card attached to
    #: the post, costing no characters (Bluesky's external embed). Where it
    #: can, that is its default placement.
    supports_link_card: bool = False
    #: False where a post with a photo carries no text of its own (Reddit's
    #: image posts are a title and the picture), so the operator is told.
    text_with_images: bool = True
    #: True where ``max_text_length`` is in UTF-8 bytes rather than characters
    #: (Threads). The quote rotation filters on bytes for these, so it never
    #: picks a quote that fits in characters but not in bytes.
    counts_bytes: bool = False
    #: Most images one post can carry here; None where nothing caps it. The
    #: poster trims a longer list to this rather than failing the platform.
    max_images: int | None = None
    #: Whether an animated GIF can be sent here (Mastodon, Facebook). A GIF
    #: goes out on its own, never alongside other photos. Elsewhere a post
    #: with one is refused for that platform, the others still go out.
    supports_gif: bool = False
    supports_video: bool = False
    #: True when a post must carry a title (Reddit).
    requires_headline: bool = False
    #: Credential inputs rendered on the Settings page.
    credential_fields: tuple[PlatformField, ...] = ()
    #: Per-post options rendered on the Compose page.
    post_option_fields: tuple[PlatformField, ...] = ()
    #: Shown in the UI where it would save someone a surprise.
    notes: str = ""

    def __init__(self, credentials: dict[str, Any] | None = None) -> None:
        self.credentials = credentials or {}

    @abstractmethod
    async def verify(self) -> VerifyResult:
        """Check the stored credentials without publishing anything."""

    async def close(self) -> None:
        """Let go of anything held between calls (a logged-in session).

        The poster calls it once a post, its thread and its link comment are
        done with this adapter. Nothing to do for most.
        """
        return None

    @abstractmethod
    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        """Publish. Raise PlatformError on failure."""

    async def add_link_comment(self, result: PostResult, link: str) -> str | None:
        """Post ``link`` as the first comment/reply under a published post.

        Returns the comment's id. Only called where ``supports_link_comment``;
        a failure here must never fail the post itself, which is already live
        -- posting_service records it as a note instead.
        """
        raise NotImplementedError(f"{self.display_name} cannot comment with a link")

    async def post_reply(
        self,
        root: PostResult,
        parent: PostResult,
        text: str,
        options: dict[str, Any] | None = None,
        images: list[Path] | None = None,
    ) -> PostResult:
        """Publish ``text`` as a reply to ``parent``, in the thread ``root`` began.

        ``images`` are the photos this one post of the thread carries; it is
        only passed when there are some. Only called where ``supports_threads``, and only after the post it
        answers is recorded as sent -- see ``posting_service._post_thread``.
        """
        raise NotImplementedError(f"{self.display_name} cannot post a thread")

    #: Whether ``fetch_metrics`` and ``list_recent`` are implemented.
    supports_metrics: bool = False
    #: The permission a token needs for the numbers, named when one is missing.
    metrics_permission: str | None = None

    async def fetch_metrics(self, external_id: str) -> Metrics:
        """The post's numbers now. Raises PostGone when the platform says it
        no longer exists, PlatformError for anything else."""
        raise NotImplementedError(f"{self.display_name} does not report numbers")

    async def fetch_followers(self) -> int | None:
        """The account's follower count now, or None where the platform does
        not say. Raises PlatformError when it could not be read."""
        return None

    #: Whether ``list_comments`` is implemented.
    supports_comments: bool = False
    #: The permission a token needs to read comments, named when one is missing.
    comments_permission: str | None = None

    async def list_comments(self, external_id: str) -> list[RemoteComment]:
        """The comments and replies under a post, every depth flattened, at most
        ``MAX_COMMENTS``. Raises PostGone when the post no longer exists,
        PlatformError for anything else."""
        raise NotImplementedError(f"{self.display_name} cannot read comments")

    async def list_recent(self, since: datetime, max_pages: int = 5) -> list[RemotePost]:
        """The account's own posts since ``since`` (naive UTC), newest first --
        top-level posts only: no replies, no reposts of others' posts. At most
        ``max_pages`` pages of the platform's listing (``metrics_http.MAX_PAGES``
        for the daily match; the history load asks for many more)."""
        raise NotImplementedError(f"{self.display_name} cannot list its posts")

    async def refresh_credentials(self) -> dict[str, Any] | None:
        """Renew a token that would otherwise expire, returning what changed.

        None -- the default -- means this platform's credentials do not age.
        Otherwise a dict of new values keyed by credential field, plus
        ``expires_in`` (seconds) when the platform says. token_refresh stores
        them; the adapter only asks.
        """
        return None

    def renews_token(self) -> bool:
        """Whether these particular credentials are renewed by refresh_credentials.

        Usually whether the adapter implements it at all; Instagram renews an
        Instagram-login token but not one made through Facebook.
        """
        return type(self).refresh_credentials is not PlatformAdapter.refresh_credentials

    async def check_token(self) -> TokenCheck | None:
        """Ask the platform when this token expires. None: it cannot say.

        A live lookup, so a warning does not rest on a date anyone remembered.
        Raises PlatformError only when the platform could not be asked; a dead
        token is ``TokenCheck(valid=False)``.
        """
        return None

    # --- Shared helpers ---

    def validate(self, content: PostContent, options: dict[str, Any] | None = None) -> None:
        """Catch what we can before spending an API call.

        Overridden by adapters with extra rules; call super() when you do.
        """
        options = options or {}

        if not content.text.strip() and not content.has_images():
            raise PlatformError(
                f"{self.display_name}: nothing to post (no text and no image).",
                invalid_content=True,
            )

        if self.max_text_length is not None:
            length = self.text_length(content.text)
            if length > self.max_text_length:
                raise PlatformError(
                    f"{self.display_name}: text is {length} characters, "
                    f"limit is {self.max_text_length}.",
                    invalid_content=True,
                )

        if content.has_images() and not self.supports_images:
            raise PlatformError(
                f"{self.display_name} does not support image posts.",
                invalid_content=True,
            )

        if self.requires_headline and not (content.headline or "").strip():
            raise PlatformError(
                f"{self.display_name} requires a title.", invalid_content=True
            )

        for path in content.image_paths:
            if not Path(path).is_file():
                raise PlatformError(
                    f"{self.display_name}: image not found at {path}.",
                    invalid_content=True,
                )

    def text_length(self, text: str) -> int:
        """Length as the platform counts it. Overridden where that differs."""
        return len(text)

    def require(self, key: str) -> str:
        """Fetch a required credential or fail with a clear message."""
        value = self.credentials.get(key)
        if not value:
            raise CredentialsMissing(self.display_name or self.name)
        return str(value)

    def has_credentials(self) -> bool:
        return all(
            self.credentials.get(f.key)
            for f in self.credential_fields
            if f.required
        )
