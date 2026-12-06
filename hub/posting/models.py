"""SQLAlchemy models.

Implements PART B of the technical spec, with three deliberate deviations:

1. ``scheduled_posts.status`` gains ``processing`` and ``partial``.
   ``processing`` is the in-flight marker the scheduler sets when it claims a
   row, so a row can never be claimed twice. ``partial`` records the real
   outcome when a post reaches some platforms but not others -- without it a
   post that made it to Bluesky but failed on Reddit would be logged as a flat
   success or a flat failure, and neither is true.

2. ``scheduled_posts.platforms`` holds an object of per-platform options rather
   than a bare list::

       {"bluesky": {}, "reddit": {"subreddit": "quotes", "flair_id": null}}

   Reddit requires a target subreddit and the spec's schema had nowhere to put
   one. A plain list is still accepted on input and normalised to this shape.

3. ``authors`` is declared before ``quotes`` so the foreign key resolves.

All datetimes are stored in UTC. The display timezone is a presentation concern
handled at the edges (see ``app.config.Settings.tz``).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)

# JSONB, not json: it sorts object keys much as MySQL's JSON type did, so
# what the app reads back is unchanged, and it supports containment queries.
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from hub.posting.database import Base

# --- Enumerations -----------------------------------------------------------
#
# Stored as VARCHAR with a CHECK constraint, not as PostgreSQL enum types:
# a new value is then a constraint change, never an ALTER TYPE.

QuoteStatus = Enum(
    "active", "archived", "inactive", name="quote_status", native_enum=False,
    create_constraint=True
)

VideoStatus = Enum(
    "uploaded",
    "transcribed",
    "captioned",
    "ready_to_post",
    "posted",
    name="video_status",
    native_enum=False,
    create_constraint=True,
)

PostSource = Enum(
    "manual",
    "recurring_quote",
    "video",
    "news_curator",
    name="post_source",
    native_enum=False,
    create_constraint=True,
)

ContentType = Enum(
    "custom_text",
    "quote",
    "video",
    "quote_image",
    "news_link",
    "image",
    "custom_card",
    name="content_type",
    native_enum=False,
    create_constraint=True,
)

PostStatus = Enum(
    "pending",
    "processing",
    "posted",
    "partial",
    "failed",
    "cancelled",
    "skipped",
    name="post_status",
    native_enum=False,
    create_constraint=True,
)

LogStatus = Enum(
    "success",
    "failed",
    "rate_limited",
    "invalid_content",
    name="log_status",
    native_enum=False,
    create_constraint=True,
)


# --- Authors ----------------------------------------------------------------


#: What an author is known for. A fixed list rather than free text so that
#: "draw this week from Self-Help" stays reliable -- a typo would silently
#: shrink the pool. Add to it here; nothing stores a value not in this tuple.
AUTHOR_FIELDS: tuple[str, ...] = (
    "Activism",
    "Business",
    "Civil Rights",
    "Creative Craft",
    "Economics",
    "Education",
    "History",
    "Journalism",
    "Literature",
    "Philosophy",
    "Poetry",
    "Politics",
    "Psychology",
    "Science",
    "Self-Help",
    "Sociology",
    "Spirituality",
    "Strategy",
)


class Author(Base):
    __tablename__ = "authors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: CITEXT: one author whatever the capitals, as MySQL's collation had it --
    #: adding a quote for "albert einstein" finds "Albert Einstein". The
    #: 255 limit is a CHECK because CITEXT has no length.
    name: Mapped[str] = mapped_column(CITEXT, unique=True, nullable=False)
    biography: Mapped[str | None] = mapped_column(Text)
    #: One of AUTHOR_FIELDS, or NULL when it is not known. Not an ENUM: adding
    #: a category should not need a migration.
    field: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )

    images: Mapped[list["AuthorImage"]] = relationship(
        back_populates="author", cascade="all, delete-orphan", lazy="selectin"
    )
    quotes: Mapped[list["Quote"]] = relationship(back_populates="author")

    __table_args__ = (
        Index("ix_authors_name", "name"),
        CheckConstraint("char_length(name) <= 255", name="ck_authors_name_length"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Author {self.id} {self.name!r}>"


class AuthorImage(Base):
    __tablename__ = "author_images"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    author_id: Mapped[int] = mapped_column(
        ForeignKey("authors.id", ondelete="CASCADE"), nullable=False
    )
    image_path: Mapped[str] = mapped_column(String(500), nullable=False)
    file_name: Mapped[str | None] = mapped_column(String(255))
    #: Set for photos imported from Wikipedia/Commons, where the licence asks
    #: for attribution. NULL for photos the operator uploaded.
    credit: Mapped[str | None] = mapped_column(String(500))
    license: Mapped[str | None] = mapped_column(String(100))
    #: Where the crop window sits when the photo is cut to fit a card, 0-100
    #: across and down. NULL is the centre. Per photo, because a scheduled card
    #: draws from the author's whole pool and no one setting suits every face.
    focus_x: Mapped[int | None] = mapped_column(SmallInteger)
    focus_y: Mapped[int | None] = mapped_column(SmallInteger)
    # Rotation state: pick least-recently-used, then least-used.
    last_used: Mapped[datetime | None] = mapped_column(DateTime)
    times_used: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    uploaded_date: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )

    author: Mapped["Author"] = relationship(back_populates="images")

    __table_args__ = (
        UniqueConstraint("author_id", "image_path", name="uq_author_image_path"),
        Index("ix_author_images_author_id", "author_id"),
        Index("ix_author_images_rotation", "author_id", "last_used", "times_used"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AuthorImage {self.id} author={self.author_id}>"


# --- Quotes -----------------------------------------------------------------


class Quote(Base):
    __tablename__ = "quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    #: Length of ``text``, stored so the Quotes page can filter on it with an
    #: index and a bulk prune of overlong quotes is a plain WHERE. Never set it
    #: directly: ``_sync_char_count`` keeps it in step with every write.
    char_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    author_id: Mapped[int] = mapped_column(ForeignKey("authors.id"), nullable=False)
    #: The book, speech or essay it came from, when the import knew. Kept to
    #: answer "where is this from"; deliberately never rendered on the card.
    source: Mapped[str | None] = mapped_column(String(500))
    # Cooldown state: the rotation never picks a quote posted inside the window.
    last_posted: Mapped[datetime | None] = mapped_column(DateTime)
    times_posted: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    status: Mapped[str] = mapped_column(
        QuoteStatus, default="active", server_default="active", nullable=False
    )

    author: Mapped["Author"] = relationship(back_populates="quotes", lazy="joined")

    @validates("text")
    def _sync_char_count(self, _key: str, value: str) -> str:
        # One place for every writer -- Compose, CSV import, the Wikiquote
        # script -- rather than each remembering to set the count.
        self.char_count = len(value or "")
        return value

    __table_args__ = (
        Index("ix_quotes_last_posted", "last_posted"),
        Index("ix_quotes_times_posted", "times_posted"),
        Index("ix_quotes_status", "status"),
        Index("ix_quotes_char_count", "char_count"),
        # Composite index matching the rotation query's ORDER BY.
        Index("ix_quotes_rotation", "status", "last_posted", "times_posted"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        preview = (self.text or "")[:40]
        return f"<Quote {self.id} {preview!r}>"


# --- Videos -----------------------------------------------------------------


class Video(Base):
    """Schema only for now.

    The Whisper/FFmpeg pipeline is deliberately not built into this app: on a
    1 vCPU / 1 GB droplet transcription and H.264 encoding would starve the web
    process. The table ships now so the local-machine worker can be pointed at
    it later without a migration.
    """

    __tablename__ = "videos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    original_file_path: Mapped[str | None] = mapped_column(String(500))
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    file_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    transcribed_at: Mapped[datetime | None] = mapped_column(DateTime)
    caption_burned_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(
        VideoStatus, default="uploaded", server_default="uploaded", nullable=False
    )
    original_transcript: Mapped[str | None] = mapped_column(Text)
    error_log: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("ix_videos_status", "status"),
        Index("ix_videos_created_at", "created_at"),
    )


# --- Scheduled posts --------------------------------------------------------


class QuoteSchedule(Base):
    """One quote schedule on the Automation page.

    What it posts and when is ``config``, a ``settings_service.QuoteAutomation``
    stored as JSON (read only through ``schedule_service.config_of``): new
    options need no migration. The columns are what is queried or counted.
    The live series is the one pending ``scheduled_posts`` row carrying this
    id, exactly as the single schedule's was.
    """

    __tablename__ = "quote_schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    config: Mapped[dict] = mapped_column(JSONB, nullable=False)
    #: Posts that went out since it was last turned on; "after N posts" ends on it.
    posts_sent: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    #: When it was last turned on; "for N weeks" counts from here.
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    #: Set when it turned itself off at its end, with why.
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    end_note: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<QuoteSchedule {self.id} {self.name!r} enabled={self.enabled}>"


class ScheduledPost(Base):
    __tablename__ = "scheduled_posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(
        PostSource, default="manual", server_default="manual", nullable=False
    )
    content_type: Mapped[str] = mapped_column(ContentType, nullable=False)

    quote_id: Mapped[int | None] = mapped_column(ForeignKey("quotes.id"))
    video_id: Mapped[int | None] = mapped_column(ForeignKey("videos.id"))
    custom_text: Mapped[str | None] = mapped_column(Text)
    custom_headline: Mapped[str | None] = mapped_column(String(280))

    # {"bluesky": {}, "reddit": {"subreddit": "quotes"}} -- see module docstring.
    platforms: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # Free-form extras: image preset, author filter for recurring series, etc.
    options: Mapped[dict | None] = mapped_column(JSONB)

    scheduled_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Cron expression or @slots/@every pattern. Non-null marks this row as the
    # live head of a series: exactly one pending row exists per series at any
    # time. Wide enough for the longest schedule the UI can build -- every day
    # of the month plus the last, at MAX_SLOTS times, is 251 characters.
    recurrence: Mapped[str | None] = mapped_column(String(512))
    cooldown_days: Mapped[int] = mapped_column(
        Integer, default=180, server_default="180", nullable=False
    )

    status: Mapped[str] = mapped_column(
        PostStatus, default="pending", server_default="pending", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Also carries the reason when status is 'skipped'.
    error_message: Mapped[str | None] = mapped_column(Text)
    retry_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    max_retries: Mapped[int] = mapped_column(
        Integer, default=3, server_default="3", nullable=False
    )
    # Path of the card rendered for this post, once one exists.
    generated_image_path: Mapped[str | None] = mapped_column(String(500))
    #: The news curator's idempotency key for this post. Unique, so a hand-off
    #: retried after a timeout -- or two racing -- can only ever insert once;
    #: the loser gets the existing row back. NULL for everything else.
    external_ref: Mapped[str | None] = mapped_column(String(64))
    #: The Automation schedule this post belongs to: its series rows, and the
    #: "Post one now" tests. SET NULL so deleting a schedule keeps its history.
    schedule_id: Mapped[int | None] = mapped_column(
        ForeignKey("quote_schedules.id", ondelete="SET NULL")
    )

    quote: Mapped["Quote | None"] = relationship(lazy="joined")
    video: Mapped["Video | None"] = relationship(lazy="joined")
    logs: Mapped[list["PostLog"]] = relationship(
        back_populates="post", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("ix_scheduled_posts_scheduled_time", "scheduled_time"),
        Index("ix_scheduled_posts_status", "status"),
        Index("ix_scheduled_posts_source", "source"),
        Index("ix_scheduled_posts_recurrence", "recurrence"),
        # The claim query filters on both and orders by time.
        Index("ix_scheduled_posts_due", "status", "scheduled_time"),
        # Named to match the migration that adds it.
        UniqueConstraint("external_ref", name="uq_scheduled_posts_external_ref"),
        Index("ix_scheduled_posts_schedule", "schedule_id", "status"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<ScheduledPost {self.id} {self.content_type} "
            f"{self.status} at {self.scheduled_time}>"
        )


# --- Credentials ------------------------------------------------------------


class ApiCredential(Base):
    """Platform credentials.

    Every secret-bearing column holds Fernet ciphertext, not plaintext -- the
    spec's schema stored raw tokens while the parameters document called for
    encryption. See ``app.security.encrypt_secret`` / ``decrypt_secret``.
    """

    __tablename__ = "api_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    access_token: Mapped[str | None] = mapped_column(Text)
    refresh_token: Mapped[str | None] = mapped_column(Text)
    token_expiry: Mapped[datetime | None] = mapped_column(DateTime)
    consumer_key: Mapped[str | None] = mapped_column(String(500))
    consumer_secret: Mapped[str | None] = mapped_column(String(500))
    api_key: Mapped[str | None] = mapped_column(String(500))
    api_secret: Mapped[str | None] = mapped_column(String(500))
    # Non-secret settings (handle, username, user agent). Secrets never go here.
    other_config: Mapped[dict | None] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )

    __table_args__ = (
        Index("ix_api_credentials_platform", "platform"),
        Index("ix_api_credentials_is_active", "is_active"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ApiCredential {self.platform} active={self.is_active}>"


# --- Post log ---------------------------------------------------------------


class AppSetting(Base):
    """Operator-editable configuration, keyed by name.

    Distinct from ``app.config.Settings``, which holds deployment facts that
    belong in .env (database URL, secrets, timezone). This table holds choices
    the operator changes from the UI -- the quote schedule's time slots,
    default cooldown, which platforms a quote goes to -- which should not
    require editing a file and restarting the service.
    """

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<AppSetting {self.key}>"


class PostLog(Base):
    """One row per platform per attempt. The audit trail for every send."""

    __tablename__ = "post_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    post_id: Mapped[int] = mapped_column(
        ForeignKey("scheduled_posts.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    post_external_id: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(LogStatus, nullable=False)
    http_status_code: Mapped[int | None] = mapped_column(Integer)
    error_message: Mapped[str | None] = mapped_column(Text)
    response_json: Mapped[str | None] = mapped_column(Text)
    attempt_number: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    posted_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )

    post: Mapped["ScheduledPost"] = relationship(back_populates="logs")

    __table_args__ = (
        Index("ix_post_log_platform", "platform"),
        Index("ix_post_log_status", "status"),
        Index("ix_post_log_posted_at", "posted_at"),
        Index("ix_post_log_post_id", "post_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<PostLog {self.id} post={self.post_id} {self.platform} {self.status}>"


class PublishedPost(Base):
    """One live post on one platform: what went out, where, and in what context.

    ``post_log`` is the audit trail -- every attempt, failures included -- and it
    stays the authority on "has this platform already taken this post"
    (``already_succeeded`` reads it, never this table). This is the clean record
    for analysis: one row per successful platform send, with the permalink the
    log drops, the exact text that platform received, and the context that
    explains a result later (card theme, photo, hashtags). A snapshot of the
    quote is kept because the quote can be edited or deleted afterwards.

    Every foreign key is SET NULL: deleting a scheduled post, quote or photo
    must not erase the fact that something was published.
    """

    __tablename__ = "published_posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    post_id: Mapped[int | None] = mapped_column(
        ForeignKey("scheduled_posts.id", ondelete="SET NULL")
    )
    #: The success row this came from; unique, so a backfill or a repeat write
    #: can never record the same send twice.
    post_log_id: Mapped[int | None] = mapped_column(
        ForeignKey("post_log.id", ondelete="SET NULL"), unique=True
    )
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    #: What the platform's own API takes to fetch this post (the media id, not
    #: a container id). NULL only when the adapter returned none.
    external_id: Mapped[str | None] = mapped_column(String(500))
    permalink: Mapped[str | None] = mapped_column(String(1000))

    #: Which attempt succeeded, and how many of this platform's attempts failed
    #: first -- the two facts a retry leaves behind.
    attempt_number: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    prior_failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    #: "system" for everything this app sent. "manual" is reserved for a later
    #: job that lists an account's posts and marks the ones not found here.
    origin: Mapped[str] = mapped_column(
        String(20), default="system", server_default="system", nullable=False
    )
    #: "live", or "removed" once a later job finds it deleted on the platform.
    status: Mapped[str] = mapped_column(
        String(20), default="live", server_default="live", nullable=False
    )
    posted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    scheduled_time: Mapped[datetime | None] = mapped_column(DateTime)

    content_type: Mapped[str | None] = mapped_column(String(30))
    quote_id: Mapped[int | None] = mapped_column(
        ForeignKey("quotes.id", ondelete="SET NULL")
    )
    quote_text: Mapped[str | None] = mapped_column(Text)
    author_name: Mapped[str | None] = mapped_column(String(255))
    author_field: Mapped[str | None] = mapped_column(String(40))
    #: The text this platform actually received, after hashtag fitting.
    text_sent: Mapped[str | None] = mapped_column(Text)
    hashtags_sent: Mapped[str | None] = mapped_column(String(500))
    topic: Mapped[str | None] = mapped_column(String(100))
    image_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    card_preset: Mapped[str | None] = mapped_column(String(20))
    #: "#shadow|#highlight" as rendered -- the theme can change afterwards.
    card_theme: Mapped[str | None] = mapped_column(String(20))
    author_image_id: Mapped[int | None] = mapped_column(
        ForeignKey("author_images.id", ondelete="SET NULL")
    )
    attribution: Mapped[str | None] = mapped_column(String(200))

    extra: Mapped[dict | None] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint("platform", "external_id", name="uq_published_platform_external"),
        Index("ix_published_posts_posted_at", "posted_at"),
        Index("ix_published_posts_platform_posted", "platform", "posted_at"),
        Index("ix_published_posts_quote_id", "quote_id"),
        Index("ix_published_posts_post_id", "post_id"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<PublishedPost {self.id} {self.platform} {self.external_id}>"


# --- Photo library ----------------------------------------------------------


class LibraryPhoto(Base):
    """A photo the operator chose to keep for reuse.

    Stored as a normalised JPEG under ``media/library/`` (see
    ``services/library.py``), never under ``uploads/``: housekeeping prunes
    uploads no post refers to, and posting deletes a post's own. A post never
    points at a library file -- picking one adds a copy to the post's photos,
    so a send can delete what it sent without touching the library.
    """

    __tablename__ = "library_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: The generated file name in media/library; never anything the client sent.
    file_name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    #: Of the stored JPEG: the same photo kept twice is one row.
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    #: When it was last picked for a post or a meme; the picker lists by it.
    last_used: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("ix_library_photos_last_used", "last_used"),)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<LibraryPhoto {self.id} {self.name!r}>"


# --- Engagement -------------------------------------------------------------


class EngagementSnapshot(Base):
    """One reading of a published post's numbers.

    Kept, never overwritten, so a post's growth can be seen and the curator
    can learn from it. Taken 1, 7, 15 and 30 days after a post went out
    (``checkpoint``), or on demand (``checkpoint`` 0). A number is NULL where the
    platform does not report it, which is not the same as zero.
    """

    __tablename__ = "engagement_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    published_post_id: Mapped[int] = mapped_column(
        ForeignKey("published_posts.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    checkpoint: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    likes: Mapped[int | None] = mapped_column(Integer)
    reposts: Mapped[int | None] = mapped_column(Integer)
    replies: Mapped[int | None] = mapped_column(Integer)
    quotes: Mapped[int | None] = mapped_column(Integer)
    views: Mapped[int | None] = mapped_column(Integer)
    saves: Mapped[int | None] = mapped_column(Integer)
    extra: Mapped[dict | None] = mapped_column(JSONB)

    __table_args__ = (
        Index("ix_engagement_post_time", "published_post_id", "fetched_at"),
        Index("ix_engagement_fetched_at", "fetched_at"),
    )

    @property
    def interactions(self) -> int:
        """Likes, reposts, replies and quotes together: the one number to sort by."""
        return sum(v or 0 for v in (self.likes, self.reposts, self.replies, self.quotes))


class PostComment(Base):
    """A comment or reply under one of the account's posts, read with its numbers.

    Read at the same checkpoints as the numbers (``engagement_service.read_comments``) and
    upserted by ``(platform, external_id)``, so a later reading updates likes and edited
    text and moves ``fetched_at`` -- which is what the metrics app's export re-reads by.
    ``own`` is the account itself answering (a thread's next post, a link comment, a reply
    to a commenter): kept, never counted as what others said. Read only: nothing here
    replies, hides or deletes.
    """

    __tablename__ = "post_comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    published_post_id: Mapped[int | None] = mapped_column(
        ForeignKey("published_posts.id", ondelete="SET NULL")
    )
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_external_id: Mapped[str | None] = mapped_column(String(255))
    author_handle: Mapped[str | None] = mapped_column(String(255))
    author_name: Mapped[str | None] = mapped_column(String(255))
    text: Mapped[str | None] = mapped_column(Text)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    likes: Mapped[int | None] = mapped_column(Integer)
    own: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint("platform", "external_id", name="uq_post_comments_platform_external"),
        Index("ix_post_comments_fetched_at", "fetched_at"),
        Index("ix_post_comments_post", "published_post_id"),
    )


class AccountSnapshot(Base):
    """An account's follower count on one day, kept so growth can be charted.

    One row per platform per UTC day (re-reading the same day replaces it). A
    platform that does not report followers has no rows, which the charts say
    rather than draw as zero.
    """

    __tablename__ = "account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String(50), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    taken_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    followers: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        UniqueConstraint("platform", "day", name="uq_account_snapshots_platform_day"),
    )


# --- A/B tests ----------------------------------------------------------------


class PostTest(Base):
    """An A/B test: posts that are the same idea done differently, to compare.

    Each test changes one thing (``change_kind``), so a result can be put down to
    it, and tests that changed the same thing can be pooled by the metrics app.
    The operator writes the expected result first (``expectation``), so it is
    on record before the numbers come in. ``verdict`` is written when the test
    closes (``services/ab_tests.close_due``): the comparison at the 7-day
    reading, kept so a later reading or a deleted post cannot change the result
    after the fact. ``excluded`` keeps a test whose result is not to be trusted
    (a big account reshared one version) out of every total, without deleting it.
    """

    __tablename__ = "post_tests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    change_kind: Mapped[str] = mapped_column(String(30), nullable=False)
    expectation: Mapped[str | None] = mapped_column(Text)
    #: "open" until the readings to compare are in, then "closed".
    status: Mapped[str] = mapped_column(
        String(20), default="open", server_default="open", nullable=False
    )
    excluded: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    excluded_reason: Mapped[str | None] = mapped_column(String(300))
    #: "manual" (posts marked on the Results page), "compose" or "curator".
    source: Mapped[str] = mapped_column(
        String(20), default="manual", server_default="manual", nullable=False
    )
    #: The curator's key for a test it handed over, so a retried hand-off joins
    #: the same test rather than starting a second.
    external_ref: Mapped[str | None] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    verdict: Mapped[dict | None] = mapped_column(JSONB)

    variants: Mapped[list[PostTestVariant]] = relationship(
        back_populates="test", cascade="all, delete-orphan", order_by="PostTestVariant.label"
    )

    __table_args__ = (Index("ix_post_tests_status", "status"),)


class PostTestVariant(Base):
    """One version in a test: "A", "B"... and what it is ("with photo")."""

    __tablename__ = "post_test_variants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    test_id: Mapped[int] = mapped_column(
        ForeignKey("post_tests.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(String(5), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300))

    test: Mapped[PostTest] = relationship(back_populates="variants")
    members: Mapped[list[PostTestMember]] = relationship(
        back_populates="variant", cascade="all, delete-orphan"
    )

    __table_args__ = (UniqueConstraint("test_id", "label", name="uq_post_test_variant_label"),)


class PostTestMember(Base):
    """A post in a version: a live post on one platform, or a post still to go out.

    A post still to go out (``scheduled_post_id``) counts with every platform
    post it becomes (``published_posts.post_id``), so the Make A/B test button
    can file both versions before either has been sent. ``test_id`` is repeated
    here so the database itself refuses one post in two versions of a test.
    """

    __tablename__ = "post_test_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    test_id: Mapped[int] = mapped_column(
        ForeignKey("post_tests.id", ondelete="CASCADE"), nullable=False
    )
    variant_id: Mapped[int] = mapped_column(
        ForeignKey("post_test_variants.id", ondelete="CASCADE"), nullable=False
    )
    published_post_id: Mapped[int | None] = mapped_column(
        ForeignKey("published_posts.id", ondelete="SET NULL")
    )
    scheduled_post_id: Mapped[int | None] = mapped_column(
        ForeignKey("scheduled_posts.id", ondelete="SET NULL")
    )

    variant: Mapped[PostTestVariant] = relationship(back_populates="members")

    __table_args__ = (
        UniqueConstraint("test_id", "published_post_id", name="uq_post_test_member_published"),
        UniqueConstraint("test_id", "scheduled_post_id", name="uq_post_test_member_scheduled"),
    )
