"""The curator's tables.

Adapted from PART B of the News Curator spec, with these changes:

- ``articles.url`` is not the unique key; ``url_hash`` is. Articles are
  matched on a *normalised* URL (tracking parameters and fragments dropped),
  and a fixed-width hash keeps the index small whatever the URL's length.
- Duplicates are found by ``title_hash``, a hash of the normalised title. The
  spec hashed title + URL, which differs whenever the source differs -- the
  one case a duplicate check exists for.
- Scores are stored on the 1-5 scale the model answers in, and
  ``combined_score`` is 0-100. The spec's formula topped out at 42 and was
  compared against 65, so it could never produce a suggestion.
- ``published_posts`` exists now, empty, so that posting (Phase 2) and
  engagement metrics (Phase 3) land without a schema change.

All datetimes are naive UTC.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from curator.database import Base

#: rss and newsapi are fetched. A publisher is a name NewsAPI credited an
#: article to: it is never fetched itself, and exists to carry a credibility.
SOURCE_TYPES: tuple[str, ...] = ("rss", "search", "newsapi", "publisher", "email")

#: A newsletter the operator's PC summarised (``curator.email_feed``). Never
#: fetched as a source of its own, never scored, and never posted: its text is
#: the operator's private mail.
EMAIL_SOURCE = "email"


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    #: One of SOURCE_TYPES.
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    #: {"url": feed} for rss, {"query": "..."} for search and newsapi, empty
    #: for a publisher. A search query is written as for Google: words,
    #: "phrases", OR, and -word to leave out.
    config: Mapped[dict | None] = mapped_column(JSON)
    #: 0-1. Shown to the model as a prior on factuality; set by the operator.
    credibility: Mapped[float] = mapped_column(Float, default=0.5, nullable=False)
    #: The outlet as a post credits it -- "according to NPR" -- when the source's
    #: own name is not how a reader would say it ("NPR World"). NULL: the name.
    attribution: Mapped[str | None] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime)
    #: The last collection failure, cleared on the next success, so a dead
    #: feed is visible on the Sources page rather than silently empty.
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )
    #: The outside rating this source is known by, or NULL for unrated. A cache
    #: of the match (``curator.ratings.link``) kept on the row so the article
    #: list can filter on it in SQL and the scorer can skip unrated outlets;
    #: the durable record of a choice the operator made is ``SourceBridge``.
    outlet_rating_id: Mapped[int | None] = mapped_column(
        ForeignKey("outlet_ratings.id", ondelete="SET NULL")
    )

    articles: Mapped[list[Article]] = relationship(back_populates="source")
    rating: Mapped[OutletRating | None] = relationship(lazy="joined")

    __table_args__ = (Index("ix_sources_outlet_rating_id", "outlet_rating_id"),)

    @property
    def credit(self) -> str:
        """How a post names this outlet: "according to <credit>"."""
        return (self.attribution or "").strip() or self.name

    @property
    def is_email(self) -> bool:
        return self.source_type == EMAIL_SOURCE

    @property
    def is_fetchable(self) -> bool:
        """Whether collection has anything to fetch for this source."""
        cfg = self.config or {}
        if self.source_type == "rss":
            return bool(cfg.get("url"))
        if self.source_type in ("search", "newsapi"):
            return bool(cfg.get("query"))
        return False


class Topic(Base):
    __tablename__ = "topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    category: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    keywords: Mapped[list | None] = mapped_column(JSON)
    #: Stored for later weighting; Phase 1 scoring does not read it.
    weight: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    #: Hashtags a post about this kind of story carries, without "#", in
    #: priority order (each platform fits as many as it has room for).
    hashtags: Mapped[list | None] = mapped_column(JSON)
    #: Threads allows one topic per post; this is the one for these stories.
    threads_topic: Mapped[str | None] = mapped_column(String(100))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )


class Article(Base):
    __tablename__ = "articles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    url_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    title_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    topic_id: Mapped[int | None] = mapped_column(
        ForeignKey("topics.id", ondelete="SET NULL")
    )
    category: Mapped[str | None] = mapped_column(String(100))
    #: Set when the same story was already stored from another source. A
    #: duplicate is kept (its source may matter later) but never scored.
    duplicate_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("articles.id", ondelete="SET NULL")
    )
    #: Why the last scoring attempt failed, so an unscored article can say why:
    #: kind is "ollama" (not reachable -- tried first next run), "reply" (the
    #: model's answer was unusable) or "error". Cleared when it is scored.
    score_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    score_error: Mapped[str | None] = mapped_column(Text)
    score_error_kind: Mapped[str | None] = mapped_column(String(10))
    score_failed_at: Mapped[datetime | None] = mapped_column(DateTime)
    #: The headline's embedding (``curator.stories``), float32 bytes: kept so a
    #: headline is embedded once, and small enough to keep for every article.
    title_embedding: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    #: "For you" (``curator.foryou``): this article's place among the week's,
    #: 0-100, by how much it resembles what the operator liked. NULL outside the
    #: feed (rated, posted, older, a duplicate) or before there are enough ratings.
    for_you: Mapped[float | None] = mapped_column(Float)
    #: The liked article it most resembles, for "Because you liked ...". Only for
    #: the top of the feed. Not a foreign key: a hint, and the schema upgrade
    #: adds plain columns only.
    for_you_because: Mapped[int | None] = mapped_column(Integer)
    #: The best ``for_you`` it ever had. Never cleared, so a story stays
    #: recommended after it leaves the week's ranking: the prune keeps the top
    #: quarter for 30 days, and the For you page's Older and Timeless views list it.
    for_you_best: Mapped[float | None] = mapped_column(Float)
    #: Outlets whose copies of this story were pruned (``housekeeping``): the
    #: copies go after a few days, and "also reported by" should not go with them.
    also_reported: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    #: The operator's "Prevent prune" tick. The prune clears it once the story
    #: has a post, which keeps it for good anyway.
    keep_from_prune: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    #: Email items only (``curator.email_feed``): the PC's id for the issue, the
    #: key a re-pull is matched on. Not unique in the schema (the upgrade cannot
    #: add a unique column); ``email_feed.store_items`` checks it instead.
    item_ref: Mapped[str | None] = mapped_column(String(255))
    #: Email items only: the PC's three key points, a list of strings.
    key_points: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    #: Email items only: what the PC said that has no column -- the one-line
    #: reason, read priority, and the topics as the PC named them.
    email_meta: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    #: The article's own text, read from its page for a summary
    #: (``curator.fulltext``), and the address it was read from. Deferred: it can
    #: be long and only summarising reads it. Cleared a few hours after it was
    #: fetched (``fulltext.prune_text``) -- only a drafting session needs it.
    full_text: Mapped[str | None] = mapped_column(Text, deferred=True)
    full_text_url: Mapped[str | None] = mapped_column(String(2048))
    full_text_at: Mapped[datetime | None] = mapped_column(DateTime)

    source: Mapped[Source] = relationship(back_populates="articles", lazy="joined")
    topic: Mapped[Topic | None] = relationship(lazy="joined")
    score: Mapped[ArticleScore | None] = relationship(
        back_populates="article",
        uselist=False,
        lazy="joined",
        cascade="all, delete-orphan",
    )
    ratings: Mapped[list[ArticleRating]] = relationship(
        back_populates="article",
        lazy="selectin",
        cascade="all, delete-orphan",
        # The id breaks a tie, so "the latest rating" is one row everywhere:
        # here, the clean-up filter and ``articles.set_reasons``.
        order_by=lambda: (ArticleRating.created_at.desc(), ArticleRating.id.desc()),
    )

    __table_args__ = (
        Index("ix_articles_title_hash", "title_hash"),
        # Foreign keys are on and this column is ON DELETE SET NULL, so without
        # an index every deleted article scanned the whole table for its copies:
        # the first big prune took a minute. "Also reported by" filters on it too.
        Index("ix_articles_duplicate_of_id", "duplicate_of_id"),
        Index("ix_articles_fetched_at", "fetched_at"),
        Index("ix_articles_published_at", "published_at"),
        Index("ix_articles_category", "category"),
        Index("ix_articles_for_you", "for_you"),
        Index("ix_articles_item_ref", "item_ref"),
        Index("ix_articles_for_you_best", "for_you_best"),
    )

    @property
    def latest_rating(self) -> ArticleRating | None:
        return self.ratings[0] if self.ratings else None

    @property
    def is_email(self) -> bool:
        """A newsletter from the operator's mailbox: private, never posted."""
        return self.source is not None and self.source.source_type == EMAIL_SOURCE


class ArticleScore(Base):
    __tablename__ = "article_scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    #: 1-5, as the model answered.
    relevance: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 0-1, computed in code from the recent trends -- not asked of the model.
    trend_boost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    #: 0-100. See scoring.combined_score; never computed anywhere else.
    combined_score: Mapped[float] = mapped_column(Float, nullable=False)
    #: The outlet's outside reliability (0-1) this score counted, so a score can
    #: be explained and rescored later. NULL on scores from before ratings.
    source_reliability: Mapped[float | None] = mapped_column(Float)
    reasoning: Mapped[str | None] = mapped_column(Text)
    #: "news" or "lasting" (``scoring.SHELF_LIVES``); NULL on older scores and
    #: when the model gave neither. A lasting For you story outlives the prune.
    shelf_life: Mapped[str | None] = mapped_column(String(10))
    trending_match: Mapped[str | None] = mapped_column(String(500))
    model_version: Mapped[str | None] = mapped_column(String(100))
    scored_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    article: Mapped[Article] = relationship(back_populates="score")

    __table_args__ = (Index("ix_article_scores_combined", "combined_score"),)


#: Why the operator rated a story as they did, picked from a fixed list so the
#: reasons can be counted and learned from. Stored as the text shown here: a
#: rename would orphan the old rows, so add to the list, do not reword it.
#: Moving an entry between groups is safe; the group is only how the form shows it.
#: Feelings point either way (an infuriating story can be a 5 or a 1), so they
#: describe the story rather than say whether it was liked.
REASON_GROUPS = (
    ("About the story", (
        "good analysis",
        "interesting story",
        "story I'm following",
        "new development",
        "affects me",
        "high stakes",
        "worth sharing",
        "underreported",
        "factual",
    )),
    ("How it made me feel", (
        "funny",
        "uplifting",
        "surprising",
        "sad",
        "alarming",
        "infuriating",
    )),
    ("Why not", (
        "not interested",
        "not my topic",
        "too local",
        "already covered",
        "old news",
        "clickbait",
        "too much opinion",
        "not factual",
        "paywalled",
    )),
)
RATING_REASONS = tuple(reason for _, reasons in REASON_GROUPS for reason in reasons)


class ArticleRating(Base):
    """The operator's judgement of an article: the training signal."""

    __tablename__ = "article_ratings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), nullable=False
    )
    #: 1 = boring, 5 = must read.
    interest: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 1 = not credible, 5 = verified. Separate from interest on purpose: an
    #: interesting but unreliable story and a dull but solid one are both
    #: things the model has to learn to tell apart.
    factuality: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The optional note. The reasons below are what the learning reads.
    feedback_text: Mapped[str | None] = mapped_column(Text)
    #: Entries from RATING_REASONS; NULL when none were picked, and on rows made
    #: before the list existed. ``none_as_null``: plain JSON stores None as the
    #: text 'null', which ``IS NULL`` does not see.
    reasons: Mapped[list | None] = mapped_column(JSON(none_as_null=True))
    #: The model that had scored the article when it was rated.
    model_version: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    article: Mapped[Article] = relationship(back_populates="ratings")

    __table_args__ = (
        Index("ix_article_ratings_article_id", "article_id"),
        Index("ix_article_ratings_created_at", "created_at"),
    )


class Trend(Base):
    __tablename__ = "trends"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    rank: Mapped[int | None] = mapped_column(Integer)
    volume: Mapped[int | None] = mapped_column(Integer)
    detected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    #: "news", "politics" or "general" (NULL on rows from before platforms were
    #: kept apart: Google's searches, so general).
    category: Mapped[str | None] = mapped_column(String(20))
    #: Set for a trend that is a story or post, not a search term. Such trends
    #: are listed but never feed the score's trend boost.
    url: Mapped[str | None] = mapped_column(String(2048))
    detail: Mapped[str | None] = mapped_column(String(255))
    #: The text's embedding (``crosstrends``), kept so an item is embedded once.
    embedding: Mapped[list | None] = mapped_column(JSON)

    __table_args__ = (Index("ix_trends_detected_at", "detected_at"),)


class TrendSubreddit(Base):
    """A subreddit listed as a trending board, managed on the Trending page."""

    __tablename__ = "trend_subreddits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: Lower-case, without "r/".
    name: Mapped[str] = mapped_column(String(21), unique=True, nullable=False)
    #: "news", "politics", "local" or "general": which view the board shows in.
    category: Mapped[str] = mapped_column(String(20), default="news", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )


class TrendCluster(Base):
    """One topic found on two or more boards in one run (``crosstrends``).

    A run adds its clusters under one ``detected_at``; the newest run is "now"
    and older ones are kept for ``TREND_WINDOW`` so scoring can still use them.
    """

    __tablename__ = "trend_clusters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    #: Board keys the topic is on, and how many platforms those make.
    boards: Mapped[list] = mapped_column(JSON, nullable=False)
    platforms: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Ids of the ``Trend`` rows grouped, for the links.
    members: Mapped[list] = mapped_column(JSON, nullable=False)
    score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    #: "embedding" or "words" (the fallback when Ollama could not embed).
    method: Mapped[str] = mapped_column(String(12), default="embedding", nullable=False)

    __table_args__ = (Index("ix_trend_clusters_detected_at", "detected_at"),)


#: Where a post is in its life. ``draft`` -> ``rejected``, or ``draft`` ->
#: ``sending`` -> ``queued`` -> ``posted`` / ``partial`` / ``failed`` /
#: ``cancelled``; ``sending`` falls back to ``approved`` (waiting for the
#: droplet) when it cannot be reached, and a refused post goes back to draft.
#: A post given a later time is ``scheduled`` instead of ``queued`` until that
#: time comes; cancelling it sends it back to ``draft``.
POST_STATUSES: tuple[str, ...] = (
    "draft", "rejected", "sending", "approved", "scheduled", "queued",
    "posted", "partial", "failed", "cancelled", "skipped",
)
#: On the droplet, outcome not known yet: ``sync`` reads these back.
LIVE_STATUSES: tuple[str, ...] = ("queued", "scheduled")


class PublishedPost(Base):
    """One story's post, from draft to sent -- and afterwards, for good.

    Not the posting app's table of the same name, which records each post
    once per platform on the droplet; this one follows the curator's side of
    it. It is kept locally for good: the droplet prunes its own copy, and this
    row -- with the engagement ``metrics`` pulled back in Phase 3 -- is what
    later training reads. The operator's edits live in ``text``: the drafts
    it ends up approving are the clearest statement of their voice.
    """

    __tablename__ = "published_posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int | None] = mapped_column(
        ForeignKey("articles.id", ondelete="SET NULL")
    )
    headline: Mapped[str | None] = mapped_column(String(500))
    #: As the model wrote it, kept to compare with what was approved.
    body: Mapped[str | None] = mapped_column(Text)
    #: The post text as it stands: the draft, then the operator's edit of it.
    text: Mapped[str | None] = mapped_column(Text)
    hashtags: Mapped[list | None] = mapped_column(JSON)
    topic: Mapped[str | None] = mapped_column(String(100))
    #: {"bluesky": {}, "facebook": {"link_placement": "comment"}}
    platforms: Mapped[list | dict | None] = mapped_column(JSON)
    #: Sent with the request so a retried hand-off cannot post twice.
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    droplet_post_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    model_version: Mapped[str | None] = mapped_column(String(100))
    #: Something the operator should look at before approving: a draft that
    #: does not credit its source, or is over length.
    draft_note: Mapped[str | None] = mapped_column(String(500))
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    #: The last thing that went wrong: the droplet's refusal, or why it could
    #: not be reached. Cleared on success.
    last_error: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    #: When the operator asked for it to go out; None means as soon as it is
    #: approved. The droplet holds the post until then, so the PC can be off.
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    #: The droplet's answer per platform: status, permalink, link-comment note.
    results: Mapped[dict | None] = mapped_column(JSON)
    #: The address the post links to, when it is not the article's own: the
    #: article's real address in place of a Google News link, or a gift link
    #: from a subscription. None uses ``article.url``.
    link: Mapped[str | None] = mapped_column(String(2048))
    #: Photos to post with it: [{"file": name under data/media, "media_id":
    #: the droplet's id once uploaded, else null}] (see curator/media.py).
    images: Mapped[list | None] = mapped_column(JSON)
    #: "article" (None on older rows): shares the story with its link.
    #: "summary": the operator's summary and commentary, no link. "commentary":
    #: only their own words. All three stay tied to the article and its rating.
    kind: Mapped[str | None] = mapped_column(String(20))
    #: Links after the story's own, in order: placed with [link 2], [link 3]...
    #: in the text, or closing the post where none is typed.
    extra_links: Mapped[list | None] = mapped_column(JSON)
    #: How it threads where a platform does: {"auto": split only where too
    #: long, "numbered": add 1/3, "link": "first" or "last" post}. The split
    #: points themselves are "---" lines in ``text`` (curator/threads.py).
    thread: Mapped[dict | None] = mapped_column(JSON)
    #: One version of an A/B test (``curator/ab.py``): the test's ``ref`` shared with its
    #: twin, this version's ``label``, ``change``, ``twin_id``... None for an ordinary post.
    ab: Mapped[dict | None] = mapped_column(JSON)
    #: A summary's tone (``curator.tones``): the key it was last drafted in.
    #: None for other kinds and for summaries from before tones.
    tone: Mapped[str | None] = mapped_column(String(20))
    metrics: Mapped[dict | None] = mapped_column(JSON)
    metrics_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )

    article: Mapped[Article | None] = relationship(lazy="joined")

    __table_args__ = (Index("ix_published_posts_status", "status"),)


POST_KINDS = {
    "article": "Share the article",
    "summary": "A summary (briefing)",
    "commentary": "Just my commentary",
}


def post_kind(post: "PublishedPost") -> str:
    return post.kind if post.kind in POST_KINDS else "article"


def post_link(post: "PublishedPost") -> str:
    """Where a post links to: its own link if it has one, else the article."""
    if post.link:
        return post.link
    return post.article.url if post.article is not None else ""


class AppState(Base):
    """Small bits of state that must survive between runs.

    The NewsAPI request count for the day lives here, because collection runs
    as separate processes (Task Scheduler, the CLI, the server) and a counter
    in memory would reset with each one.
    """

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class OutletRating(Base):
    """What one rating provider says about one outlet, as of one import.

    One row per provider and outlet, never merged: where MBFC and AllSides
    disagree the disagreement is the information, and ``retrieved_at`` says how
    stale each answer is. Ratings are an outlet's, not an article's, and
    nothing here is linked to a ``Source``: a source finds its ratings at
    lookup time (``curator.ratings.match``), so there is no second record of
    "which feed is which outlet" to drift.

    The ``*_score`` columns are this app's own ordinal reading of the
    provider's label (``curator.ratings.normalise``) and are NULL when the
    provider gave no label or one we do not map; the raw labels are kept so a
    mapping can be fixed without a re-download.
    """

    __tablename__ = "outlet_ratings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: "mbfc", ...
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The provider's own id for the outlet, as text.
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    outlet_name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: ``normalise.name_key(outlet_name)``, so a name match is an indexed lookup.
    name_key: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Bare lower-case host without "www." -- how a feed or article URL is matched.
    domain: Mapped[str | None] = mapped_column(String(255))
    #: The provider's category (MBFC "Bias": Left-Center, Questionable, ...).
    category: Mapped[str | None] = mapped_column(String(60))
    #: The label the lean was read from, and its place from -1 (far left) to +1
    #: (far right): the midpoint of MBFC's published bias band for that label.
    lean: Mapped[str | None] = mapped_column(String(60))
    lean_score: Mapped[float | None] = mapped_column(Float)
    #: The factual-reporting label, and 0 (worst) to 1 (best). From ``raw_score``
    #: when MBFC gave a number (1 - n/10), else from the middle of the label's band.
    reliability: Mapped[str | None] = mapped_column(String(60))
    reliability_score: Mapped[float | None] = mapped_column(Float)
    #: The provider's own number, untouched. MBFC's runs 0 (best) to 10 (worst).
    raw_score: Mapped[float | None] = mapped_column(Float)
    credibility: Mapped[str | None] = mapped_column(String(60))
    country: Mapped[str | None] = mapped_column(String(120))
    media_type: Mapped[str | None] = mapped_column(String(60))
    source_url: Mapped[str | None] = mapped_column(String(500))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint("provider", "provider_id", name="uq_outlet_ratings_provider_id"),
        Index("ix_outlet_ratings_domain", "domain"),
        Index("ix_outlet_ratings_name_key", "name_key"),
    )


class SourceBridge(Base):
    """The operator's decision that a source *is* this rated outlet.

    Keyed by the source's name (``ratings.normalise.name_key``), not its row,
    so it outlives the source being recreated and covers spellings that
    normalise alike, and it points at the outlet by provider and the provider's
    own id, so it survives a re-import or a rebuilt database. It beats every
    automatic rule. ``Source.outlet_rating_id`` is the resolved copy.
    """

    __tablename__ = "source_bridges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )

    __table_args__ = (UniqueConstraint("name_key", name="uq_source_bridges_name_key"),)
