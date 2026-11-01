"""The posting app's posts as the analysis pages see them, from this database's copy.

Moved here from the posting app's ``services/metrics_service.py``; the maths is the same, only
where the posts come from changed (the daily copy here, not the posting database):

- **A post's numbers are its latest reading**, attributed to the local day it went out. Readings
  are taken 1, 7, 15 and 30 days after posting, so there is no daily count to plot.
- **NULL is not zero.** A sum is None where no post reported that number (Bluesky has no views).
- **Score** is a post's interactions over what is usual on its platform in the window (the
  median, the mean where the median is 0), because a Reddit score, a Bluesky like and a Facebook
  reaction are on different scales. A thread's numbers are the whole thread's, as the posting app
  stores them, so threads score higher by design.
- Removed posts, dry runs and posts the platform never gave an id are left out, as there.
- **A post sent to several platforms is one post** where platforms are not told apart ("All"):
  the posting app's scheduled post is the link (``posting_item.scheduled_post_id``), see
  ``merge_cross_posts``. Counts go by posts, interactions add up, and the score is the average of
  the platform scores (each is against its own platform's usual, so they can be averaged).
- **Best times compare like with like**: ``load_timing`` scores each post on its latest reading
  taken at least ``MIN_CHECKPOINT`` days in (7, 15 or 30), against the usual for its platform *at
  that same checkpoint* over every post stored. So a post a day old is not judged at all, and an old
  post the history load read once (its 30-day number) is never compared with a new post's day-7
  count. A slot's figure is its *median* post, so one viral post cannot make a slot "best", and a
  cell of the heatmap needs ``CELL_MIN`` different posts.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncConnection

from . import emotions, text

#: The numbers a chart can show.
METRICS = ("interactions", "views", "reach", "likes", "reposts", "replies", "quotes", "saves")
METRIC_NAMES = {"interactions": "Interactions", "views": "Views", "reach": "Reach", "likes": "Likes",
                "reposts": "Reposts", "replies": "Replies", "quotes": "Quotes", "saves": "Saves"}
SPIKE_MIN_DAYS = 7
SPIKE_Z = 3.5
#: A heatmap cell with fewer scored posts than this is drawn faint and never called "best".
CELL_MIN = 3
#: "Best times" windows the page offers: query value -> (label, days; None = everything).
TIMING = {"7": ("Last 7 days", 7), "28": ("Last 28 days", 28), "90": ("Last 90 days", 90), "365": ("Last 12 months", 365),
          "all": ("All time", None)}
DEFAULT_TIMING = "90"
#: The youngest reading timing uses: 7 days after posting (the posting app reads at 1, 7, 15 and 30).
MIN_CHECKPOINT = 7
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

CROSS = ("sentiment", "word", "weekday", "hour", "format", "topic", "emotion")


@dataclass(frozen=True, slots=True)
class Filters:
    platform: str = ""
    sentiment: str = ""
    word: str = ""
    weekday: int | None = None
    hour: int | None = None
    format: str = ""
    topic: str = ""
    emotion: str = ""

    def without(self, *names: str) -> Filters:
        blank = {"sentiment": "", "word": "", "weekday": None, "hour": None, "format": "", "topic": "", "emotion": ""}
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
    #: Interactions at the reading timing uses (see ``load_timing``; None until one is in).
    early: int | None = None

    def __post_init__(self) -> None:
        if not self.platforms:
            self.platforms = (self.platform,)

    @property
    def interactions(self) -> int | None:
        """None when never read: no reading yet is not engagement of nothing."""
        if not self.read:
            return None
        return sum(v or 0 for v in (self.likes, self.reposts, self.replies, self.quotes))

    def number(self, metric: str) -> int | None:
        return self.interactions if metric == "interactions" else getattr(self, metric)

    @property
    def sentiment(self) -> float:
        return self.features.sentiment if self.features else 0.0


async def load_posts(conn: AsyncConnection, since: datetime, until: datetime, tz: ZoneInfo,
                     platform: str = "") -> list[PostRow]:
    """Posts that went out in [since, until), each with its latest reading."""
    rows = (await conn.execute(sql(
        "SELECT c.id, c.url, c.published_at, c.kind ckind, c.origin, s.name platform, "
        "  p.content_type, p.kind_key, p.kind_label, p.topic, p.author_field, p.image_count, p.scheduled_post_id, "
        "  (SELECT t.body FROM content_text t WHERE t.content_item_id = c.id ORDER BY t.fetched_at DESC, t.id DESC LIMIT 1) body "
        "FROM content_item c JOIN account a ON a.id = c.account_id JOIN source s ON s.id = a.source_id "
        "LEFT JOIN posting_item p ON p.content_item_id = c.id "
        "WHERE a.external_id LIKE 'posting:%' AND c.availability = 'public' AND c.published_at >= :s AND c.published_at < :e "
        "  AND c.external_id NOT LIKE 'dryrun-%' AND c.external_id NOT LIKE 'posting-id:%' "
        + ("AND s.name = :p " if platform else "") + "ORDER BY c.published_at, c.id"),
        {"s": since, "e": until, "p": platform})).all()
    if not rows:
        return []
    readings = {r.content_item_id: r for r in await conn.execute(sql(
        "SELECT s.content_item_id, s.likes, s.reposts, s.comments, s.quotes, s.views, s.saves, s.reach, s.thread_posts "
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
        ))
    return out


def score_posts(rows: list[PostRow], early: bool = False) -> None:
    """Each post's features and its score against its platform's usual, in place.

    ``early`` scores the day-7 reading (``PostRow.early``) instead of the latest one, for timing."""
    def value(row: PostRow) -> int | None:
        return row.early if early else row.interactions

    by_platform: dict[str, list[int]] = defaultdict(list)
    for row in rows:
        if value(row) is not None:
            by_platform[row.platform].append(value(row))
    baseline = {}
    for platform, values in by_platform.items():
        usual = statistics.median(values)
        baseline[platform] = usual if usual > 0 else (sum(values) / len(values) or 1)
    for row in rows:
        row.features = text.features_of(
            text=row.text, format_label=None if row.kind.key == OUTSIDE else row.kind.label,
            author_field=row.author_field, image_count=row.image_count, hour=row.local.hour, weekday=row.local.weekday(),
            uses_hashtags=row.platform != "threads")
        row.score = value(row) / baseline[row.platform] if value(row) is not None and row.platform in baseline else None


def merge_cross_posts(rows: list[PostRow]) -> list[PostRow]:
    """One post sent to Bluesky, Mastodon, Threads, Facebook and Instagram is one post, not five.

    Rows that share the posting app's scheduled post are merged into one (the earliest time; the
    text of the platform that is not Threads, the longest if several, because Threads' own text can
    be shorter; interactions, views, reach and saves summed, a number nobody reported staying
    unknown). Its score is the average of the platforms' scores, as each is already against its own
    platform's usual. Call after ``score_posts``. A post made outside the app has no scheduled post
    and stays as it is.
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
        out.append(replace(
            rep, platforms=tuple(sorted({p for m in group for p in m.platforms})), topic=threads or rep.topic,
            posted_at=min(m.posted_at for m in group), local=min(m.local for m in group),
            read=any(m.read for m in group), likes=total(m.likes for m in group), reposts=total(m.reposts for m in group),
            replies=total(m.replies for m in group), quotes=total(m.quotes for m in group), views=total(m.views for m in group),
            saves=total(m.saves for m in group), reach=total(m.reach for m in group), parts=max(m.parts for m in group),
            tags=tuple(dict.fromkeys(t for m in group for t in m.tags)),
            score=sum(scores) / len(scores) if scores else None, early=sum(early) if early else None))
    return out


async def checkpoint_readings(conn: AsyncConnection) -> dict[int, tuple[str, dict[int, int]]]:
    """Every posting-app post's interactions at each checkpoint of ``MIN_CHECKPOINT`` days or more:
    {content_item id: (platform, {checkpoint: interactions})}, the latest reading at a checkpoint winning."""
    result = await conn.execute(sql(
        "SELECT s.content_item_id, src.name platform, s.checkpoint, s.likes, s.reposts, s.comments, s.quotes "
        "FROM item_snapshot s JOIN content_item c ON c.id = s.content_item_id JOIN account a ON a.id = c.account_id "
        "JOIN source src ON src.id = a.source_id "
        "WHERE a.external_id LIKE 'posting:%' AND s.basis = 'cumulative' AND s.checkpoint >= :cp ORDER BY s.taken_at, s.id"),
        {"cp": MIN_CHECKPOINT})
    out: dict[int, tuple[str, dict[int, int]]] = {}
    for r in result:
        out.setdefault(r.content_item_id, (r.platform, {}))[1][r.checkpoint] = sum(
            v or 0 for v in (r.likes, r.reposts, r.comments, r.quotes))
    return out


def checkpoint_baselines(readings: dict[int, tuple[str, dict[int, int]]]) -> dict[tuple[str, int], float]:
    """What is usual on each platform at each checkpoint: the median (the mean where that is 0)."""
    values: dict[tuple[str, int], list[int]] = defaultdict(list)
    for platform, by_cp in readings.values():
        for cp, n in by_cp.items():
            values[(platform, cp)].append(n)
    out = {}
    for key, vs in values.items():
        usual = statistics.median(vs)
        out[key] = usual if usual > 0 else (sum(vs) / len(vs) or 1)
    return out


async def load_timing(conn: AsyncConnection, until: datetime, tz: ZoneInfo, days: int | None,
                      platform: str = "") -> tuple[list[PostRow], int]:
    """The posts that say when to post: the last ``days`` before ``until`` (None: all of them), one
    row per post. Each is scored on its latest reading at ``MIN_CHECKPOINT`` days or more against
    the usual for its platform at that checkpoint. The second number is how many posts were left
    out for having no such reading yet (under a week old, or never read)."""
    since = until - timedelta(days=days) if days else datetime(2000, 1, 1)
    rows = await load_posts(conn, since, until, tz, platform)
    readings = await checkpoint_readings(conn)
    usual = checkpoint_baselines(readings)
    kept = []
    for r in rows:
        if r.id not in readings:
            continue
        cp = max(readings[r.id][1])
        r.early = readings[r.id][1][cp]
        kept.append((r, cp))
    score_posts([r for r, _ in kept], early=True)  # features; the score is set just below
    for r, cp in kept:
        r.score = r.early / usual[(r.platform, cp)]
    posts = [r for r, _ in kept]
    return (posts if platform else merge_cross_posts(posts)), len(rows) - len(posts)


def narrow(rows: list[PostRow], f: Filters) -> list[PostRow]:
    """Apply the cross-filters (the ones a click on a chart adds)."""
    out = rows
    if f.sentiment:
        out = [r for r in out if r.features and r.features.sentiment_label == f.sentiment]
    if f.word:
        out = [r for r in out if f.word in text.words(r.text) or f"#{f.word.lstrip('#')}" in r.tags]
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


# --- Figures -------------------------------------------------------------------------------------


def total(values) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def totals(rows: list[PostRow]) -> dict:
    with_views = [r for r in rows if r.views is not None and r.interactions is not None]
    viewed = sum(r.views for r in with_views)
    return {
        "posts": len(rows), "views": total(r.views for r in rows), "reach": total(r.reach for r in rows),
        "interactions": total(r.interactions for r in rows),
        "engagement_rate": (sum(r.interactions for r in with_views) / viewed) if viewed else None,
    }


def change(now_value, before) -> float | None:
    if now_value is None or before in (None, 0):
        return None
    return (now_value - before) / before


def by_day(rows: list[PostRow], metric: str) -> dict[date, float]:
    """Each local day posts went out: the metric summed over them (absent: nothing went out)."""
    out: dict[date, list] = defaultdict(list)
    for r in rows:
        out[r.local.date()].append(r.number(metric))
    return {d: total(v) or 0 for d, v in out.items()}


def detect_spikes(rows: list[PostRow], metric: str) -> list[dict]:
    """Days far above the usual, by modified z-score (median and MAD, so one huge day does not
    hide itself by lifting the baseline). Needs ``SPIKE_MIN_DAYS`` days with a number."""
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
    ``top``: the three best cells with at
    least ``CELL_MIN`` scored posts; thinner cells are shown faint and never called best. ``days``
    and ``bands`` say the same by weekday and by part of the day, which have more posts behind each
    figure than a single hour does."""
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
                      "score": round(statistics.median(s), 2) if s else None, "thin": len(s) < CELL_MIN}
    ranked = sorted((c for c in cells.values() if not c["thin"]), key=lambda c: (-c["score"], c["weekday"], c["hour"]))

    def marginal(key_of, labels: list[str]) -> list[dict]:
        by: dict[str, list[float]] = defaultdict(list)
        n: dict[str, int] = defaultdict(int)
        for r in rows:
            n[key_of(r)] += 1
            if r.score is not None:
                by[key_of(r)].append(r.score)
        out = [{"label": label, "posts": n[label], "score": round(statistics.median(by[label]), 2) if by[label] else None,
                "thin": len(by[label]) < CELL_MIN} for label in labels]
        best = max((o for o in out if not o["thin"]), key=lambda o: o["score"], default=None)
        for o in out:
            o["best"] = o is best
        return out

    bands = [label for _, _, label in text.TIME_BANDS] + ["night"]
    return {"cells": cells, "top": ranked[:3], "max": max((c["score"] for c in cells.values() if c["score"] is not None), default=0),
            "days": marginal(lambda r: text.WEEKDAYS[r.local.weekday()], list(text.WEEKDAYS)),
            "bands": marginal(lambda r: text.time_band(r.local.hour), bands),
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
        out.append({"key": key, "label": label_of(key, group), "posts": len(group), "read": len(read),
                    "score": round(sum(scores) / len(scores), 2) if scores else None,
                    "per_post": round(sum(r.interactions for r in read) / len(read), 1) if read else None,
                    "interactions": total(r.interactions for r in group), "views": total(r.views for r in group)})
    return out


def platform_bars(rows: list[PostRow]) -> list[dict]:
    """Per platform. ``per_post`` is raw interactions per post (platforms count different
    things); the score is what compares them."""
    return sorted(_bars(rows, lambda r: r.platform, lambda k, g: k.capitalize()), key=lambda b: b["key"])


def format_bars(rows: list[PostRow]) -> list[dict]:
    out = _bars(rows, lambda r: r.kind.key, lambda k, g: g[0].kind.label)
    return sorted(out, key=lambda b: (-(b["score"] or 0), -b["posts"], b["label"]))


def emotion_bars(rows: list[PostRow]) -> list[dict]:
    """Per emotion, with ``neutral`` (nothing stood out) kept as the yardstick, listed last."""
    out = _bars(rows, lambda r: r.features.emotion if r.features else None,
                lambda k, g: emotions.ADJECTIVES.get(k, k))
    return sorted(out, key=lambda b: (b["key"] == emotions.NEUTRAL, -(b["score"] or 0), -b["posts"], b["key"]))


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


async def growth(conn: AsyncConnection, ids: list[int]) -> dict[int, list[tuple[int, int | None]]]:
    """Each post's (checkpoint, interactions) at its 1/7/15/30-day readings ("Refresh now", checkpoint
    0, left out: it sits between checkpoints and would make a climb look like a wobble)."""
    if not ids:
        return {}
    from sqlalchemy import bindparam

    result = await conn.execute(sql(
        "SELECT content_item_id, checkpoint, likes, reposts, comments, quotes FROM item_snapshot "
        "WHERE content_item_id IN :ids AND basis = 'cumulative' AND checkpoint > 0 ORDER BY content_item_id, checkpoint, taken_at"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": ids})
    out: dict[int, dict[int, int]] = defaultdict(dict)
    for r in result:
        out[r.content_item_id][r.checkpoint] = sum(v or 0 for v in (r.likes, r.reposts, r.comments, r.quotes))
    return {k: sorted(v.items()) for k, v in out.items()}
