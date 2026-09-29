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
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from curator.database import Base

#: rss and newsapi are fetched. A publisher is a name NewsAPI credited an
#: article to: it is never fetched itself, and exists to carry a credibility.
SOURCE_TYPES: tuple[str, ...] = ("rss", "newsapi", "publisher")


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    #: One of SOURCE_TYPES.
    source_type: Mapped[str] = mapped_column(String(20), nullable=False)
    #: {"url": feed} for rss, {"query": "..."} for newsapi, empty for a publisher.
    config: Mapped[dict | None] = mapped_column(JSON)
    #: 0-1. Shown to the model as a prior on factuality; set by the operator.
    credibility: Mapped[float] = mapped_column(Float, default=0.5, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime)
    #: The last collection failure, cleared on the next success, so a dead
    #: feed is visible on the Sources page rather than silently empty.
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )

    articles: Mapped[list[Article]] = relationship(back_populates="source")

    @property
    def is_fetchable(self) -> bool:
        """Whether collection has anything to fetch for this source."""
        cfg = self.config or {}
        if self.source_type == "rss":
            return bool(cfg.get("url"))
        if self.source_type == "newsapi":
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
        order_by="ArticleRating.created_at.desc()",
    )

    __table_args__ = (
        Index("ix_articles_title_hash", "title_hash"),
        Index("ix_articles_fetched_at", "fetched_at"),
        Index("ix_articles_published_at", "published_at"),
        Index("ix_articles_category", "category"),
    )

    @property
    def latest_rating(self) -> ArticleRating | None:
        return self.ratings[0] if self.ratings else None


class ArticleScore(Base):
    __tablename__ = "article_scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    #: 1-5, as the model answered.
    relevance: Mapped[int] = mapped_column(Integer, nullable=False)
    factuality: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 0-1, computed in code from the recent trends -- not asked of the model.
    trend_boost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    #: 0-100. See scoring.combined_score; never computed anywhere else.
    combined_score: Mapped[float] = mapped_column(Float, nullable=False)
    reasoning: Mapped[str | None] = mapped_column(Text)
    trending_match: Mapped[str | None] = mapped_column(String(500))
    model_version: Mapped[str | None] = mapped_column(String(100))
    scored_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    article: Mapped[Article] = relationship(back_populates="score")

    __table_args__ = (Index("ix_article_scores_combined", "combined_score"),)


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
    feedback_text: Mapped[str | None] = mapped_column(Text)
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

    __table_args__ = (Index("ix_trends_detected_at", "detected_at"),)


class PublishedPost(Base):
    """A post handed to the droplet. Unused until Phase 2.

    Kept locally for good: the droplet prunes its own copy, and this row --
    with the engagement ``metrics`` pulled back in Phase 3 -- is what later
    training reads.
    """

    __tablename__ = "published_posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    article_id: Mapped[int | None] = mapped_column(
        ForeignKey("articles.id", ondelete="SET NULL")
    )
    headline: Mapped[str | None] = mapped_column(String(500))
    body: Mapped[str | None] = mapped_column(Text)
    platforms: Mapped[list | dict | None] = mapped_column(JSON)
    #: Sent with the request so a retried hand-off cannot post twice.
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    droplet_post_id: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    metrics: Mapped[dict | None] = mapped_column(JSON)
    metrics_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.current_timestamp(), nullable=False
    )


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
