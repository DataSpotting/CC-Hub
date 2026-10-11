from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

USER_AGENT = "NewsCurator/0.1 (personal news reader; single user)"
TIMEOUT_SECONDS = 20.0


class CollectorError(Exception):
    """A source could not be read. Recorded on the source; the run continues."""


@dataclass
class CollectedArticle:
    title: str
    url: str
    summary: str | None = None
    content: str | None = None
    #: Aware or naive-UTC; ``ingest`` normalises it.
    published_at: datetime | None = None
    #: Who published it, when that is not the source that collected it.
    #: NewsAPI is a search over many outlets, and credibility belongs to the
    #: outlet, not to the query that happened to find it.
    publisher: str | None = None


@dataclass
class CollectedTrend:
    name: str
    rank: int
    volume: int | None = None
    #: "news", "politics", ... when the platform says what kind of thing it is;
    #: None leaves the feed's own default.
    category: str | None = None
    #: Where to read it, for platforms whose trend is a story or a post.
    url: str | None = None
    #: Who it came from: the outlet, the subreddit.
    detail: str | None = None
