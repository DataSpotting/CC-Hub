"""The posting app's posts as the analysis pages see them, from this database's copy.

Moved here from the posting app's ``services/metrics_service.py`` (that page is gone since
2026-11-05); where the posts come from changed (the daily copy here), and the rules below were
changed here since:

- **A post's numbers are its latest reading**, attributed to the local day it went out. Readings
  are taken 1, 7, 15 and 30 days after posting, so there is no daily count to plot.
- **Interactions are likes, reposts, replies, quotes and saves** (saves since 2026-11-05, the
  operator's choice; only Instagram reports them, and a score is within one platform, so they
  move Instagram's totals and nothing else's scale).
- **NULL is not zero.** A sum is None where no post reported that number (Bluesky has no views).
- **Score** is a post's interactions over what is usual on its platform, and *usual* is always
  the same thing (``score_posts``): the median of that platform's posts from the
  ``BASELINE_DAYS`` (90) before it, **read at the same checkpoint** -- a post scored on its
  day-7 reading is set against other posts' day-7 readings, never against an old post's 30-day
  number. Whatever days the page shows, a post's score is the same. Fewer than
  ``BASELINE_MIN`` posts to compare with is no score. A thread's numbers are the whole
  thread's, so threads score higher by design.
- Removed posts, dry runs and posts the platform never gave an id are left out.
- **A post sent to several platforms is one post** where platforms are not told apart ("All"):
  the posting app's scheduled post is the link (``posting_item.scheduled_post_id``), see
  ``merge_cross_posts``. Counts go by posts, interactions add up, and the score is the average of
  the platform scores (each is against its own platform's usual, so they can be averaged).
- **Nothing is called best on fewer than ``text.MIN_GROUP`` (10) posts** (the operator's rule):
  What works, the reasons, the boards, the type and emotion bars, the best slots, days and
  bands. A heatmap cell is still shaded from ``CELL_MIN`` (3) posts.
- **Best times** use only readings at least ``MIN_CHECKPOINT`` (7) days in, so a post a day old
  is not judged, and a slot's figure is its *median* post, so one viral post cannot make it best.
"""
from __future__ import annotations

import bisect
import statistics
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncConnection

from . import emotions, text

#: The numbers a chart can show. ``per_k`` is interactions per 1,000 followers (a rate).
METRICS = ("interactions", "views", "reach", "likes", "reposts", "replies", "quotes", "saves", "per_k")
METRIC_NAMES = {"interactions": "Interactions", "views": "Views", "reach": "Reach", "likes": "Likes",
                "reposts": "Reposts", "replies": "Replies", "quotes": "Quotes", "saves": "Saves",
                "per_k": "Per 1,000 followers"}
#: What adds up to interactions, in the order the mix chart stacks them.
MIX = ("likes", "reposts", "replies", "quotes", "saves")
SPIKE_MIN_DAYS = 7
SPIKE_Z = 3.5
#: A heatmap cell with fewer scored posts than this is drawn faint; one needs BEST_MIN to be called best.
CELL_MIN = 3
#: "Best" needs this many scored posts behind it, as everywhere else (text.MIN_GROUP).
BEST_MIN = text.MIN_GROUP
#: A post's usual is its platform's posts from this many days before it, at the same checkpoint.
BASELINE_DAYS = 90
#: Fewer posts than this to compare with gives no score.
BASELINE_MIN = 5
#: "Best times" windows the page offers: query value -> (label, days; None = everything).
TIMING = {"7": ("Last 7 days", 7), "28": ("Last 28 days", 28), "90": ("Last 90 days", 90), "365": ("Last 12 months", 365),
          "all": ("All time", None)}
DEFAULT_TIMING = "90"
#: The youngest reading timing uses: 7 days after posting (the posting app reads at 1, 7, 15 and 30).
MIN_CHECKPOINT = 7
#: The posting app's checkpoints, in days after posting.
CHECKPOINTS = (1, 7, 15, 30)
#: A follower count at most this many days older than a post is "its" count.
FOLLOWER_STALE_DAYS = 7
EXAMPLES_PER_EMOTION = 3
EXAMPLE_CHARS = 220
TRIGGERS_SHOWN = 6
OUTSIDE = "outside"
#: Labels for posts pulled before the posting app sent its own (``posting_item.kind_label``).
KIND_LABELS = {
    "custom_text": "Text post", "quote": "Quote (text)", "quote_image": "Quote card", "image": "Photo post",
    "custom_card": "Own-photo card", "news_link": "News link", "video": "Video", "thread": "Thread",
    "text_photo": "Text + photo", "quote_photo": "Quote + photo", OUTSIDE: "Posted outside the app",
    "article": "News link", "post": "Post",
}


@dataclass(frozen=True, slots=True)
class Kind:
    key: str
    label: str


def to_local(when: datetime, tz: ZoneInfo) -> datetime:
    return when.replace(tzinfo=UTC).astimezone(tz).replace(tzinfo=None)


def local_day_start(day: date, tz: ZoneInfo) -> datetime:
    """Local midnight of ``day`` as naive UTC (a day with a clock change is 23 or 25 hours)."""
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC).replace(tzinfo=None)


# --- Filters ---------------------------------------------------------------------------------

CROSS = ("sentiment", "word", "tag", "weekday", "hour", "format", "topic", "emotion")


@dataclass(frozen=True, slots=True)
class Filters:
    platform: str = ""
    sentiment: str = ""
    word: str = ""
    #: A hashtag, without its "#": only posts that used it as a hashtag (not the bare word).
    tag: str = ""
    weekday: int | None = None
    hour: int | None = None
    format: str = ""
    topic: str = ""
    emotion: str = ""

    def without(self, *names: str) -> Filters:
        blank = {"sentiment": "", "word": "", "tag": "", "weekday": None, "hour": None, "format": "", "topic": "", "emotion": ""}
        return replace(self, **{n: blank[n] for n in names})

    @property
    def active(self) -> dict[str, object]:
        return {n: getattr(self, n) for n in CROSS if getattr(self, n) not in ("", None)}


def parse_filters(params) -> Filters:
    """Query-string values to Filters; anything unreadable is dropped, not an error."""
    def small_int(name: str, top: int) -> int | None:
        value = params.get(name, "")
        return int(value) if value.isascii() and value.isdigit() and int(value) <= top else None

    emotion = params.get("emotion", "").strip().lower()
    return Filters(
        platform=params.get("platform", "").strip().lower()[:30],
        sentiment=s if (s := params.get("tone", "")) in ("positive", "neutral", "negative") else "",
        word=params.get("word", "").strip().lower()[:40],
        tag=params.get("tag", "").strip().lower().lstrip("#")[:100],
        weekday=small_int("weekday", 6), hour=small_int("hour", 23),
        format=params.get("format", "").strip().lower()[:30],
        topic=params.get("topic", "").strip().lower()[:100],
        emotion=emotion if emotion in (*emotions.EMOTIONS, emotions.NEUTRAL) else "",
    )


# --- Loading -----------------------------------------------------------------------------------


@dataclass(slots=True)
class PostRow:
    id: int
    platform: str
    posted_at: datetime
    local: datetime
    text: str
    permalink: str | None
    kind: Kind
    author_field: str | None
    image_count: int
    topic: str | None
    read: bool
    likes: int | None
    reposts: int | None
    replies: int | None
    quotes: int | None
    views: int | None
    saves: int | None
    reach: int | None
    parts: int = 1
    tags: tuple[str, ...] = ()
    features: text.Features | None = None
    score: float | None = None
    #: The platforms this post went to (one, unless several are merged into one post).
    platforms: tuple[str, ...] = ()
    #: The posting app's scheduled post: posts that share it were one post sent to several platforms.
    sched: int | None = None
    #: Interactions at the checkpoint the score used (``checkpoint``), None when unscored.
    early: int | None = None
    checkpoint: int | None = None
    #: The quote's author, the card's layout, and the links (count; where the first went).
    author_name: str | None = None
    card_layout: str | None = None
    link_count: int | None = None
    link_placement: str | None = None
    #: A thread's opening post's own interactions (None for a post, or a reading without it).
    head: int | None = None
    #: Per 1,000 followers: interactions and followers of the platforms that had a count that day.
    k_num: int | None = None
    k_den: int | None = None
    #: What the curator knew about a news post's story (``curator_post``); None for any other post.
    story: dict | None = None

    def __post_init__(self) -> None:
        if not self.platforms:
            self.platforms = (self.platform,)

    @property
    def interactions(self) -> int | None:
        """None when never read: no reading yet is not engagement of nothing."""
        if not self.read:
            return None
        return sum(v or 0 for v in (self.likes, self.reposts, self.replies, self.quotes, self.saves))

    @property
    def per_k(self) -> float | None:
        return self.k_num / self.k_den * 1000 if self.k_num is not None and self.k_den else None

    def number(self, metric: str) -> float | None:
        if metric == "interactions":
            return self.interactions
        if metric == "per_k":
            return self.per_k
        return getattr(self, metric)

    @property
    def sentiment(self) -> float:
        return self.features.sentiment if self.features else 0.0


def interactions_of(likes, reposts, replies, quotes, saves) -> int:
    return sum(v or 0 for v in (likes, reposts, replies, quotes, saves))


async def load_posts(conn: AsyncConnection, since: datetime, until: datetime, tz: ZoneInfo,
                     platform: str = "") -> list[PostRow]:
    """Posts that went out in [since, until), each with its latest reading."""
    rows = (await conn.execute(sql(
        "SELECT c.id, c.url, c.published_at, c.kind ckind, c.origin, s.name platform, "
        "  p.content_type, p.kind_key, p.kind_label, p.topic, p.author_field, p.image_count, p.scheduled_post_id, "
        "  p.author_name, p.card_layout, p.link_count, p.link_placement, "
        "  cp.kind cur_kind, cp.story_topic, cp.outlet, cp.outlet_band, cp.hours_to_post, cp.edited, cp.rating_interest, "
        "  (SELECT t.body FROM content_text t WHERE t.content_item_id = c.id ORDER BY t.fetched_at DESC, t.id DESC LIMIT 1) body "
        "FROM content_item c JOIN account a ON a.id = c.account_id JOIN source s ON s.id = a.source_id "
        "LEFT JOIN posting_item p ON p.content_item_id = c.id "
        "LEFT JOIN curator_post cp ON cp.scheduled_post_id = p.scheduled_post_id "
        "WHERE a.external_id LIKE 'posting:%' AND c.availability = 'public' AND c.published_at >= :s AND c.published_at < :e "
        "  AND c.external_id NOT LIKE 'dryrun-%' AND c.external_id NOT LIKE 'posting-id:%' "
        + ("AND s.name = :p " if platform else "") + "ORDER BY c.published_at, c.id"),
        {"s": since, "e": until, "p": platform})).all()
    if not rows:
        return []
    readings = {r.content_item_id: r for r in await conn.execute(sql(
        "SELECT s.content_item_id, s.likes, s.reposts, s.comments, s.quotes, s.views, s.saves, s.reach, s.thread_posts, "
        "  s.head_likes, s.head_reposts, s.head_comments, s.head_quotes, s.head_saves "
        "FROM item_snapshot s JOIN (SELECT i.content_item_id, MAX(i.taken_at) t FROM item_snapshot i "
        "  JOIN content_item c ON c.id = i.content_item_id JOIN account a ON a.id = c.account_id "
        "  WHERE i.basis = 'cumulative' AND a.external_id LIKE 'posting:%' AND c.published_at >= :s AND c.published_at < :e "
        "  GROUP BY i.content_item_id) m ON m.content_item_id = s.content_item_id AND m.t = s.taken_at "
        "WHERE s.basis = 'cumulative' ORDER BY s.id"), {"s": since, "e": until})}
    out = []
    for r in rows:
        snap = readings.get(r.id)
        key = r.kind_key or (OUTSIDE if r.origin == "manual" else r.ckind)
        body = r.body or ""
        heads = (snap.head_likes, snap.head_reposts, snap.head_comments, snap.head_quotes, snap.head_saves) if snap else ()
        out.append(PostRow(
            id=r.id, platform=r.platform, posted_at=r.published_at, local=to_local(r.published_at, tz), text=body,
            permalink=r.url, kind=Kind(key, r.kind_label or KIND_LABELS.get(key, key.replace("_", " ").capitalize())),
            author_field=r.author_field, image_count=r.image_count or 0,
            topic=(r.topic or None) if r.platform == "threads" else None, read=snap is not None,
            likes=snap.likes if snap else None, reposts=snap.reposts if snap else None,
            replies=snap.comments if snap else None, quotes=snap.quotes if snap else None,
            views=snap.views if snap else None, saves=snap.saves if snap else None, reach=snap.reach if snap else None,
            parts=(snap.thread_posts or 1) if snap else 1,
            # Threads tags a post with one topic, not hashtags, so its hashtags are not measured.
            tags=() if r.platform == "threads" else tuple(dict.fromkeys(text.hashtags(body))),
            platforms=(r.platform,), sched=r.scheduled_post_id,
            author_name=r.author_name or None, card_layout=r.card_layout or None,
            link_count=r.link_count, link_placement=r.link_placement or None,
            head=interactions_of(*heads) if any(v is not None for v in heads) else None,
            story=None if r.cur_kind is None else {
                "kind": r.cur_kind, "topic": r.story_topic, "outlet": r.outlet, "band": r.outlet_band,
                "hours": float(r.hours_to_post) if r.hours_to_post is not None else None,
                "edited": None if r.edited is None else bool(r.edited), "interest": r.rating_interest},
        ))
    return out


# --- Scoring: against the same platform, the 90 days before, at the same checkpoint -----------

#: {content item: (platform, posted_at, {checkpoint: interactions})}
Readings = dict[int, tuple[str, datetime, dict[int, int]]]


async def checkpoint_readings(conn: AsyncConnection, since: datetime | None = None, until: datetime | None = None,
                              min_cp: int = 1) -> Readings:
    """Posting-app posts' interactions at each checkpoint of ``min_cp`` days or more, for posts that
    went out in [since, until) (everything when None); the latest reading at a checkpoint wins.
    "Refresh now" readings (checkpoint 0) never count: they sit between checkpoints."""
    result = await conn.execute(sql(
        "SELECT s.content_item_id, src.name platform, c.published_at, s.checkpoint, s.likes, s.reposts, s.comments, s.quotes, s.saves "
        "FROM item_snapshot s JOIN content_item c ON c.id = s.content_item_id JOIN account a ON a.id = c.account_id "
        "JOIN source src ON src.id = a.source_id "
        "WHERE a.external_id LIKE 'posting:%' AND s.basis = 'cumulative' AND s.checkpoint >= :cp "
        "  AND c.availability = 'public' AND c.published_at >= :s AND c.published_at < :e ORDER BY s.taken_at, s.id"),
        {"cp": max(min_cp, 1), "s": since or datetime(2000, 1, 1), "e": until or datetime(2100, 1, 1)})
    out: Readings = {}
    for r in result:
        out.setdefault(r.content_item_id, (r.platform, r.published_at, {}))[2][r.checkpoint] = interactions_of(
            r.likes, r.reposts, r.comments, r.quotes, r.saves)
    return out


def _usual(values: list[int]) -> float:
    usual = statistics.median(values)
    return usual if usual > 0 else (sum(values) / len(values) or 1)


def rolling_baselines(readings: Readings) -> dict[tuple[str, int], tuple[list[datetime], list[int]]]:
    """Per (platform, checkpoint): posting times and values, oldest first, for ``usual_before``."""
    by: dict[tuple[str, int], list[tuple[datetime, int]]] = defaultdict(list)
    for platform, posted, by_cp in readings.values():
        for cp, n in by_cp.items():
            by[(platform, cp)].append((posted, n))
    out = {}
    for key, pairs in by.items():
        pairs.sort(key=lambda p: p[0])
        out[key] = ([p[0] for p in pairs], [p[1] for p in pairs])
    return out


def usual_before(baselines, platform: str, cp: int, when: datetime) -> float | None:
    """The platform's usual at checkpoint ``cp`` over the ``BASELINE_DAYS`` before ``when``."""
    times, values = baselines.get((platform, cp), ([], []))
    lo = bisect.bisect_left(times, when - timedelta(days=BASELINE_DAYS))
    hi = bisect.bisect_left(times, when)
    window = values[lo:hi]
    return _usual(window) if len(window) >= BASELINE_MIN else None


def add_features(rows: list[PostRow]) -> None:
    for row in rows:
        row.features = text.features_of(
            text=row.text, format_label=None if row.kind.key == OUTSIDE else row.kind.label,
            author_field=row.author_field, image_count=row.image_count, hour=row.local.hour, weekday=row.local.weekday(),
            uses_hashtags=row.platform != "threads", author_name=row.author_name, card_layout=row.card_layout,
            link=link_label(row.link_count, row.link_placement), story=row.story)


def score_posts(rows: list[PostRow], readings: Readings, min_cp: int = 1) -> None:
    """Each post's features and its score, in place. The score uses the post's latest reading at a
    checkpoint of ``min_cp`` days or more, against ``usual_before`` at that checkpoint. ``readings``
    must cover the ``BASELINE_DAYS`` before the oldest row (``scored_posts`` sees to it)."""
    add_features(rows)
    baselines = rolling_baselines(readings)
    for row in rows:
        row.score = row.early = row.checkpoint = None
        mine = readings.get(row.id)
        cps = [cp for cp in (mine[2] if mine else {}) if cp >= min_cp]
        if not cps:
            continue
        cp = max(cps)
        usual = usual_before(baselines, row.platform, cp, row.posted_at)
        row.early, row.checkpoint = mine[2][cp], cp
        row.score = mine[2][cp] / usual if usual else None


async def scored_posts(conn: AsyncConnection, since: datetime, until: datetime, tz: ZoneInfo, platform: str = "",
                       min_cp: int = 1) -> list[PostRow]:
    """``load_posts`` with features and scores (one row per platform; see ``merge_cross_posts``)."""
    rows = await load_posts(conn, since, until, tz, platform)
    if rows:
        first = min(r.posted_at for r in rows)
        score_posts(rows, await checkpoint_readings(conn, first - timedelta(days=BASELINE_DAYS), until, min_cp), min_cp)
    return rows


def merge_cross_posts(rows: list[PostRow]) -> list[PostRow]:
    """One post sent to Bluesky, Mastodon, Threads, Facebook and Instagram is one post, not five.

    Rows that share the posting app's scheduled post are merged into one (the earliest time; the
    text of the platform that is not Threads, the longest if several, because Threads' own text can
    be shorter; interactions, views, reach and saves summed, a number nobody reported staying
    unknown). Its score is the average of the platforms' scores, as each is already against its own
    platform's usual. Call after scoring. A post made outside the app has no scheduled post and
    stays as it is.
    """
    groups: dict[int, list[PostRow]] = defaultdict(list)
    for r in rows:
        if r.sched is not None:
            groups[r.sched].append(r)
    out: list[PostRow] = []
    done: set[int] = set()
    for r in rows:
        group = groups.get(r.sched, []) if r.sched is not None else []
        if len(group) < 2:
            out.append(r)
            continue
        if r.sched in done:
            continue
        done.add(r.sched)
        rep = max(group, key=lambda m: (m.platform != "threads", len(m.text), -m.id))
        scores = [m.score for m in group if m.score is not None]
        early = [m.early for m in group if m.early is not None]
        threads = next((m.topic for m in group if m.topic), None)
        followed = [m for m in group if m.k_den]
        out.append(replace(
            rep, platforms=tuple(sorted({p for m in group for p in m.platforms})), topic=threads or rep.topic,
            posted_at=min(m.posted_at for m in group), local=min(m.local for m in group),
            read=any(m.read for m in group), likes=total(m.likes for m in group), reposts=total(m.reposts for m in group),
            replies=total(m.replies for m in group), quotes=total(m.quotes for m in group), views=total(m.views for m in group),
            saves=total(m.saves for m in group), reach=total(m.reach for m in group), parts=max(m.parts for m in group),
            tags=tuple(dict.fromkeys(t for m in group for t in m.tags)),
            head=total(m.head for m in group),
            k_num=sum(m.k_num or 0 for m in followed) if followed else None,
            k_den=sum(m.k_den for m in followed) if followed else None,
            score=sum(scores) / len(scores) if scores else None, early=sum(early) if early else None))
    return out


async def load_timing(conn: AsyncConnection, until: datetime, tz: ZoneInfo, days: int | None,
                      platform: str = "") -> tuple[list[PostRow], list[PostRow], int]:
    """The posts that say when to post: the last ``days`` before ``until`` (None: all of them).
    Scored as everywhere (``score_posts``) but only on readings ``MIN_CHECKPOINT`` days in or more.
    Returns (one row per post, one row per platform, how many were left out for having no such
    reading yet -- under a week old, never read, or too few posts before them to say what is usual)."""
    since = until - timedelta(days=days) if days else datetime(2000, 1, 1)
    rows = await scored_posts(conn, since, until, tz, platform, MIN_CHECKPOINT)
    kept = [r for r in rows if r.score is not None]
    return (kept if platform else merge_cross_posts(kept)), kept, len(rows) - len(kept)


def attach_followers(rows: list[PostRow], follow: dict[str, list[tuple[date, int]]]) -> None:
    """Each post's platform's follower count on the day it went out (the latest reading on or before
    that day, at most ``FOLLOWER_STALE_DAYS`` old), for interactions per 1,000 followers. A post from
    before follower counts began gets none. Call before ``merge_cross_posts``."""
    for row in rows:
        row.k_num = row.k_den = None
        points = follow.get(row.platform) or []
        day = row.local.date()
        i = bisect.bisect_right([d for d, _ in points], day) - 1
        if i < 0 or (day - points[i][0]).days > FOLLOWER_STALE_DAYS or not points[i][1] or row.interactions is None:
            continue
        row.k_num, row.k_den = row.interactions, points[i][1]


def narrow(rows: list[PostRow], f: Filters) -> list[PostRow]:
    """Apply the cross-filters (the ones a click on a chart adds)."""
    out = rows
    if f.sentiment:
        out = [r for r in out if r.features and r.features.sentiment_label == f.sentiment]
    if f.word:
        out = [r for r in out if f.word in text.words(r.text) or f"#{f.word.lstrip('#')}" in r.tags]
    if f.tag:
        out = [r for r in out if f.tag in {t.lstrip("#").lower() for t in r.tags}]
    if f.weekday is not None:
        out = [r for r in out if r.local.weekday() == f.weekday]
    if f.hour is not None:
        out = [r for r in out if r.local.hour == f.hour]
    if f.format:
        out = [r for r in out if r.kind.key == f.format]
    if f.topic:
        out = [r for r in out if r.topic and r.topic.lower() == f.topic]
    if f.emotion:
        out = [r for r in out if r.features and r.features.emotion == f.emotion]
    return out


def tag_options(rows: list[PostRow]) -> list[tuple[str, int]]:
    """Hashtags used in these posts, most used first: (tag without "#", posts)."""
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        for t in {t.lstrip("#").lower() for t in r.tags}:
            counts[t] += 1
    return sorted(counts.items(), key=lambda tc: (-tc[1], tc[0]))


def topic_options(rows: list[PostRow]) -> list[tuple[str, int]]:
    """Threads topics used in these posts, most used first: (topic, posts)."""
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        if r.topic:
            counts[r.topic.lower()] += 1
    return sorted(counts.items(), key=lambda tc: (-tc[1], tc[0]))


# --- Figures -------------------------------------------------------------------------------------


def total(values) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def totals(rows: list[PostRow]) -> dict:
    with_views = [r for r in rows if r.views is not None and r.interactions is not None]
    viewed = sum(r.views for r in with_views)
    followed = [r for r in rows if r.k_den]
    return {
        "posts": len(rows), "views": total(r.views for r in rows), "reach": total(r.reach for r in rows),
        "interactions": total(r.interactions for r in rows),
        "engagement_rate": (sum(r.interactions for r in with_views) / viewed) if viewed else None,
        "per_k": (sum(r.k_num for r in followed) / sum(r.k_den for r in followed) * 1000) if followed else None,
    }


def change(now_value, before) -> float | None:
    if now_value is None or before in (None, 0):
        return None
    return (now_value - before) / before


def by_day(rows: list[PostRow], metric: str) -> dict[date, float]:
    """Each local day posts went out: the metric summed over them (absent: nothing went out).
    ``per_k`` is not a sum: see ``by_day_ratio``."""
    out: dict[date, list] = defaultdict(list)
    for r in rows:
        out[r.local.date()].append(r.number(metric))
    return {d: total(v) or 0 for d, v in out.items()}


def by_day_ratio(rows: list[PostRow]) -> tuple[dict[date, int], dict[date, int]]:
    """Per local day: interactions and followers of the posts that had a follower count, so a
    bucket's rate is its interactions over its followers (never an average of averages)."""
    num: dict[date, int] = defaultdict(int)
    den: dict[date, int] = defaultdict(int)
    for r in rows:
        if r.k_den:
            num[r.local.date()] += r.k_num or 0
            den[r.local.date()] += r.k_den
    return dict(num), dict(den)


def detect_spikes(rows: list[PostRow], metric: str) -> list[dict]:
    """Days far above the usual, by modified z-score (median and MAD, so one huge day does not
    hide itself by lifting the baseline). Needs ``SPIKE_MIN_DAYS`` days with a number."""
    if metric == "per_k":
        return []  # a rate per day says nothing a spike in interactions does not
    days: dict[date, list[PostRow]] = defaultdict(list)
    for r in rows:
        days[r.local.date()].append(r)
    present = [(d, total(x.number(metric) for x in g), len(g)) for d, g in sorted(days.items())]
    present = [p for p in present if p[1] is not None]
    if len(present) < SPIKE_MIN_DAYS:
        return []
    values = [v for _, v, _ in present]
    median = statistics.median(values)
    mad = statistics.median(abs(v - median) for v in values)
    if mad == 0:
        mad = (sum(abs(v - median) for v in values) / len(values)) / 1.2533 or 1
        scale = 0.6745 * 1.2533
    else:
        scale = 0.6745
    out = []
    for day, value, posts in present:
        z = scale * (value - median) / mad if mad else 0.0
        if value > median and z >= SPIKE_Z:
            out.append({"date": day, "value": value, "posts": posts, "z": round(z, 1), "typical": round(median, 1)})
    return out


def best_times(rows: list[PostRow]) -> dict:
    """Weekday x hour, local: posts and their median score (one viral post cannot carry a slot).
    A cell with fewer than ``CELL_MIN`` scored posts is faint; ``top`` is the three best cells with
    at least ``BEST_MIN``. ``days`` and ``bands`` say the same by weekday and by quarter of the day
    (6 am-noon, noon-6 pm, 6 pm-midnight, midnight-6 am), which have more posts behind each figure;
    one needs ``BEST_MIN`` scored posts to be called best, and fewer is greyed."""
    scores: dict[tuple[int, int], list[float]] = defaultdict(list)
    counts: dict[tuple[int, int], int] = defaultdict(int)
    for r in rows:
        key = (r.local.weekday(), r.local.hour)
        counts[key] += 1
        if r.score is not None:
            scores[key].append(r.score)
    cells = {}
    for key, n in counts.items():
        s = scores.get(key, [])
        cells[key] = {"weekday": key[0], "hour": key[1], "posts": n,
                      "score": round(statistics.median(s), 2) if s else None, "thin": len(s) < CELL_MIN,
                      "scored": len(s)}
    ranked = sorted((c for c in cells.values() if c["scored"] >= BEST_MIN),
                    key=lambda c: (-c["score"], c["weekday"], c["hour"]))

    def marginal(key_of, labels: list[str]) -> list[dict]:
        by: dict[str, list[float]] = defaultdict(list)
        n: dict[str, int] = defaultdict(int)
        for r in rows:
            n[key_of(r)] += 1
            if r.score is not None:
                by[key_of(r)].append(r.score)
        out = [{"label": label, "posts": n[label], "score": round(statistics.median(by[label]), 2) if by[label] else None,
                "thin": len(by[label]) < BEST_MIN} for label in labels]
        best = max((o for o in out if not o["thin"]), key=lambda o: o["score"], default=None)
        for o in out:
            o["best"] = o is best
        return out

    return {"cells": cells, "top": ranked[:3], "max": max((c["score"] for c in cells.values() if c["score"] is not None), default=0),
            "days": marginal(lambda r: text.WEEKDAYS[r.local.weekday()], list(text.WEEKDAYS)),
            "bands": marginal(lambda r: text.time_band(r.local.hour), list(text.BAND_ORDER)),
            "posts": len(rows), "first": min((r.local.date() for r in rows), default=None),
            "last": max((r.local.date() for r in rows), default=None)}


def _bars(rows: list[PostRow], key_of, label_of) -> list[dict]:
    by: dict[str, list[PostRow]] = defaultdict(list)
    for r in rows:
        if (k := key_of(r)) is not None:
            by[k].append(r)
    out = []
    for key, group in by.items():
        scores = [r.score for r in group if r.score is not None]
        read = [r for r in group if r.interactions is not None]
        followed = [r for r in group if r.k_den]
        out.append({"key": key, "label": label_of(key, group), "posts": len(group), "read": len(read),
                    "scored": len(scores), "thin": len(scores) < text.MIN_GROUP,
                    "score": round(sum(scores) / len(scores), 2) if scores else None,
                    "per_post": round(sum(r.interactions for r in read) / len(read), 1) if read else None,
                    "per_k": round(sum(r.k_num for r in followed) / sum(r.k_den for r in followed) * 1000, 2) if followed else None,
                    "interactions": total(r.interactions for r in group), "views": total(r.views for r in group)})
    return out


def platform_bars(rows: list[PostRow]) -> list[dict]:
    """Per platform. ``per_post`` is raw interactions per post (platforms count different
    things); the score is what compares them, and ``per_k`` sets each against its audience."""
    return sorted(_bars(rows, lambda r: r.platform, lambda k, g: k.capitalize()), key=lambda b: b["key"])


def format_bars(rows: list[PostRow]) -> list[dict]:
    out = _bars(rows, lambda r: r.kind.key, lambda k, g: g[0].kind.label)
    return sorted(out, key=lambda b: (b["thin"], -(b["score"] or 0), -b["posts"], b["label"]))


def emotion_bars(rows: list[PostRow]) -> list[dict]:
    """Per emotion, with ``neutral`` (nothing stood out) kept as the yardstick, listed last."""
    out = _bars(rows, lambda r: r.features.emotion if r.features else None,
                lambda k, g: emotions.ADJECTIVES.get(k, k))
    return sorted(out, key=lambda b: (b["key"] == emotions.NEUTRAL, b["thin"], -(b["score"] or 0), -b["posts"], b["key"]))


def emotion_examples(rows: list[PostRow], per: int = EXAMPLES_PER_EMOTION) -> dict[str, list[dict]]:
    """A few posts per emotion, most interactions first (unread last), with the words behind the label."""
    by: dict[str, list[PostRow]] = defaultdict(list)
    for r in rows:
        if r.features:
            by[r.features.emotion].append(r)
    out = {}
    for key, group in by.items():
        group.sort(key=lambda r: (r.interactions is None, -(r.interactions or 0), -r.features.feelings.get(key, 0.0), -r.id))
        out[key] = [{"row": r, "text": r.text if len(r.text) <= EXAMPLE_CHARS else r.text[:EXAMPLE_CHARS - 3].rstrip() + "...",
                     "words": r.features.triggers.get(key, [])[:TRIGGERS_SHOWN]} for r in group[:per]]
    return out


def leaderboards(rows: list[PostRow]) -> dict:
    """Hashtags across the platforms that use them (not Threads), and Threads' one topic per post on its own board."""
    def entry(r: PostRow, labels: list[str]) -> text.Entry:
        return text.Entry(labels, r.id, r.platform, r.score, r.interactions, r.posted_at.isoformat())

    return {
        "hashtags": text.leaderboard(entry(r, [f"#{t.lstrip('#')}" for t in r.tags]) for r in rows if r.tags),
        "topics": text.leaderboard(entry(r, [r.topic]) for r in rows if "threads" in r.platforms and r.topic),
    }


def reasons_table(rows: list[PostRow]) -> dict:
    return text.groups((r.features, r.score) for r in rows if r.score is not None and r.features)


def reasons_for(row: PostRow, table: dict) -> list[str]:
    return text.reasons(row.features, table) if row.features and (row.score or 0) >= 1 else []


# --- Threads, pace, frequency ------------------------------------------------------------------------


def thread_opening(rows: list[PostRow]) -> dict | None:
    """How much of a thread's interactions its opening post earns: the median share over threads
    whose reading kept the opening post's own numbers and had any interactions."""
    shares = [r.head / r.interactions for r in rows
              if r.parts > 1 and r.head is not None and r.interactions and r.head <= r.interactions]
    if not shares:
        return None
    return {"share": statistics.median(shares), "threads": len(shares), "thin": len(shares) < text.MIN_GROUP}


def pace(readings: Readings) -> list[dict]:
    """How a post's 30-day interactions arrive, per platform: the average share in by day 1, then in
    days 2-7, 8-15 and 16-30. From posts read at all four checkpoints with something by day 30;
    each post counts equally (a big post does not set the shape), and a count that fell (a like
    taken back) is held at its highest, so the shares are never negative and add up to 100%."""
    by: dict[str, list[list[float]]] = defaultdict(list)
    for platform, _, cps in readings.values():
        if not all(cp in cps for cp in CHECKPOINTS) or cps[30] <= 0:
            continue
        running, shares = 0, []
        for cp in CHECKPOINTS:
            value = min(max(cps[cp], running), cps[30])
            shares.append((value - running) / cps[30])
            running = value
        by[platform].append(shares)
    out = []
    for platform, posts in sorted(by.items()):
        n = len(posts)
        out.append({"platform": platform, "posts": n, "thin": n < text.MIN_GROUP,
                    "shares": [sum(p[i] for p in posts) / n for i in range(len(CHECKPOINTS))]})
    return out


#: Days are grouped by how many posts went out on that platform that day.
FREQUENCY_GROUPS = ("1 post", "2 posts", "3 or more")


def frequency(rows: list[PostRow]) -> list[dict]:
    """Does posting more in a day spread the same attention thinner, or add to it? One platform's
    local day is one unit, grouped by how many posts it had: the median score of those posts (each
    against its platform's usual, so platforms mix) and the average interactions a day. Rows must
    be one per platform (not merged). A group needs ``text.MIN_GROUP`` days to be read."""
    days: dict[tuple[str, date], list[PostRow]] = defaultdict(list)
    for r in rows:
        days[(r.platform, r.local.date())].append(r)
    groups: dict[str, list[list[PostRow]]] = defaultdict(list)
    for posts in days.values():
        groups[FREQUENCY_GROUPS[min(len(posts), 3) - 1]].append(posts)
    out = []
    for label in FREQUENCY_GROUPS:
        group = groups.get(label, [])
        scores = [r.score for posts in group for r in posts if r.score is not None]
        sums = [total(r.interactions for r in posts) for posts in group]
        read = [s for s in sums if s is not None]
        out.append({"label": label, "days": len(group), "posts": sum(len(p) for p in group),
                    "score": round(statistics.median(scores), 2) if scores else None,
                    "per_day": round(sum(read) / len(read), 1) if read else None, "thin": len(group) < text.MIN_GROUP})
    return out


# --- Labels -----------------------------------------------------------------------------------------

#: Where a post's first link went (the posting app's ``link_placement``).
LINK_PLACES = {"post": "a link in the post", "comment": "a link in the first comment", "card": "a link as a preview card",
               "inline": "a link where the text says", "thread_last": "a link at the end of the thread"}


def link_label(count: int | None, placement: str | None) -> str | None:
    """"no link", where the link went, or "a link (where not recorded)"; None when not known at all."""
    if count is None:
        return None
    if count == 0:
        return "no link"
    return LINK_PLACES.get(placement or "", "a link (where not recorded)")
