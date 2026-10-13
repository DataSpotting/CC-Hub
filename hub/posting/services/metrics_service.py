"""Everything the Analytics page draws, computed from published posts and their
latest reading.

Posts are loaded once for a window and filters, then every widget is a pure
function of that list -- so the maths is testable without a database, and a
cross-filter (click a platform, a heatmap cell, a word...) is just another
condition on the same list.

**What "over time" means.** A post's numbers are attributed to the local day it
*went out*, at its latest reading. That is the honest series the readings
allow: they are taken 1, 7, 15 and 30 days after posting, not every day, so
there is no daily view count to plot. The page says so.

**NULL is not zero.** A sum is None where no post in the bucket reported that
number (Bluesky has no views); only a reported 0 is 0.

**Score** is a post's interactions divided by what is usual on its platform
(the median of the window, the mean where the median is 0). Reddit scores,
Bluesky likes and Facebook reactions are on different scales, so raw totals
across them say little about *which post* did well; the score does.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AccountSnapshot,
    EngagementSnapshot,
    PublishedPost,
    ScheduledPost,
)
from app.timeutils import local_day_start, to_local, utcnow
from services import emotions, engagement_service, post_insights, post_kinds
from services.platforms import registry

PERIODS = (7, 30, 90)
DEFAULT_DAYS = 30
MAX_DAYS = 365
#: The numbers a chart can be switched between.
METRICS = ("views", "reach", "interactions", "likes", "reposts", "replies", "quotes", "saves")
#: Spike detection wants this many days with posts before it says anything.
SPIKE_MIN_DAYS = 7
SPIKE_Z = 3.5
#: A heatmap cell with fewer posts than this is drawn faint and never called "best".
CELL_MIN = 2
#: The most posts a drill-down returns.
POST_LIMIT = 200


# --- Filters ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Filters:
    platforms: tuple[str, ...] = ()
    days: int = DEFAULT_DAYS
    start: date | None = None
    end: date | None = None
    kind: str = ""
    field: str = ""
    #: Cross-filters: a click on a chart adds one of these.
    sentiment: str = ""
    word: str = ""
    weekday: int | None = None
    hour: int | None = None
    day: date | None = None
    post: int | None = None
    format: str = ""
    topic: str = ""
    emotion: str = ""
    compare: bool = True

    def window(self, now: datetime) -> tuple[datetime, datetime]:
        """The UTC range this covers: custom dates (inclusive) or the last ``days``."""
        if self.start is not None and self.end is not None and self.start <= self.end:
            return local_day_start(self.start), local_day_start(self.end + timedelta(days=1))
        return now - timedelta(days=self.days), now

    def without(self, *names: str) -> Filters:
        blank = {"sentiment": "", "word": "", "weekday": None, "hour": None, "day": None, "post": None, "format": "", "topic": "", "emotion": ""}
        return replace(self, **{n: blank[n] for n in names})


def parse_filters(
    *,
    platform: str = "",
    days: str = "",
    start: str = "",
    end: str = "",
    kind: str = "",
    author_field: str = "",
    sentiment: str = "",
    word: str = "",
    weekday: str = "",
    hour: str = "",
    day: str = "",
    post: str = "",
    format: str = "",
    topic: str = "",
    emotion: str = "",
    compare: str = "1",
) -> Filters:
    """Query-string values to a Filters; anything unreadable is dropped, not an error."""
    from app import form_values

    platforms = tuple(dict.fromkeys(p for p in platform.split(",") if p in registry.ADAPTERS))
    count = form_values.digits(days)
    wd, hr = form_values.digits(weekday), form_values.digits(hour)
    return Filters(
        platforms=platforms,
        days=min(count, MAX_DAYS) if count else DEFAULT_DAYS,
        start=form_values.day(start),
        end=form_values.day(end),
        kind=kind[:30],
        field=author_field[:40],
        sentiment=sentiment if sentiment in ("positive", "neutral", "negative") else "",
        word=word.strip().lower()[:40],
        weekday=wd if wd is not None and 0 <= wd <= 6 else None,
        hour=hr if hr is not None and 0 <= hr <= 23 else None,
        day=form_values.day(day),
        post=form_values.digits(post),
        format=format.strip().lower()[:30],
        topic=topic.strip().lower()[:100],
        emotion=emotion.strip().lower() if emotion.strip().lower() in (*emotions.EMOTIONS, emotions.NEUTRAL) else "",
        compare=compare not in ("0", "false", ""),
    )


# --- Loading ------------------------------------------------------------------------------


@dataclass(slots=True)
class PostRow:
    id: int
    platform: str
    posted_at: datetime
    local: datetime
    text: str
    content_type: str | None
    author_field: str | None
    image_count: int
    permalink: str | None
    origin: str
    read: bool
    likes: int | None
    reposts: int | None
    replies: int | None
    quotes: int | None
    views: int | None
    saves: int | None
    reach: int | None
    kind: post_kinds.Kind
    tags: tuple[str, ...] = ()
    topic: str | None = None
    #: Posts in the thread this row stands for (1 for an ordinary post), and the
    #: first post's own numbers when the totals are a whole thread's.
    parts: int = 1
    head: dict | None = None
    features: post_insights.Features | None = None
    score: float | None = None

    @property
    def interactions(self) -> int | None:
        """None when never read: a post with no reading has no engagement yet,
        which is not the same as engagement of nothing."""
        if not self.read:
            return None
        return sum(v or 0 for v in (self.likes, self.reposts, self.replies, self.quotes))

    def number(self, metric: str) -> int | None:
        return self.interactions if metric == "interactions" else getattr(self, metric)

    @property
    def sentiment(self) -> float:
        return self.features.sentiment if self.features else 0.0


def latest_snapshot_ids():
    """Each post's most recent reading, as a subquery of snapshot ids."""
    newest = (
        select(
            EngagementSnapshot.published_post_id.label("pid"),
            func.max(EngagementSnapshot.fetched_at).label("at"),
        )
        .group_by(EngagementSnapshot.published_post_id)
        .subquery()
    )
    return (
        select(func.max(EngagementSnapshot.id).label("sid"))
        .join(
            newest,
            (EngagementSnapshot.published_post_id == newest.c.pid)
            & (EngagementSnapshot.fetched_at == newest.c.at),
        )
        .group_by(EngagementSnapshot.published_post_id)
        .subquery()
    )


def _reach(extra: dict | None) -> int | None:
    value = (extra or {}).get("reach")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def load_posts(
    session: AsyncSession, filters: Filters, since: datetime, until: datetime
) -> list[PostRow]:
    """Live posts that went out in [since, until), each with its latest reading."""
    latest = latest_snapshot_ids()
    query = (
        select(PublishedPost, EngagementSnapshot)
        .outerjoin(
            EngagementSnapshot,
            (EngagementSnapshot.published_post_id == PublishedPost.id)
            & EngagementSnapshot.id.in_(select(latest.c.sid)),
        )
        .where(
            PublishedPost.status == "live",
            PublishedPost.external_id.is_not(None),
            PublishedPost.external_id.not_like(f"{engagement_service.DRY_RUN_PREFIX}%"),
            PublishedPost.posted_at >= since,
            PublishedPost.posted_at < until,
        )
        .order_by(PublishedPost.posted_at, PublishedPost.id)
    )
    if filters.platforms:
        query = query.where(PublishedPost.platform.in_(filters.platforms))
    if filters.kind:
        query = query.where(PublishedPost.content_type == filters.kind)
    if filters.field:
        query = query.where(PublishedPost.author_field == filters.field)
    rows = []
    for post, snap in (await session.execute(query)).all():
        local = to_local(post.posted_at)
        # A thread is one row, but its tone, feeling and words are the whole
        # thread's: its first post alone is usually the hook.
        thread = post_kinds.thread_texts(post.extra)
        text = "\n\n".join(thread) if thread else (post.text_sent or post.quote_text or "")
        rows.append(PostRow(
            id=post.id, platform=post.platform, posted_at=post.posted_at, local=local,
            text=text, content_type=post.content_type, author_field=post.author_field,
            image_count=post.image_count or 0, permalink=post.permalink, origin=post.origin,
            read=snap is not None,
            likes=snap.likes if snap else None, reposts=snap.reposts if snap else None,
            replies=snap.replies if snap else None, quotes=snap.quotes if snap else None,
            views=snap.views if snap else None, saves=snap.saves if snap else None,
            reach=_reach(snap.extra) if snap else None,
            kind=post_kinds.kind_of_published(post),
            tags=tuple(dict.fromkeys(post_insights.hashtags(text))),
            topic=(post.topic or None) if post.platform == "threads" else None,
            parts=len(thread) if thread else 1,
            head=(snap.extra or {}).get("head") if snap and isinstance((snap.extra or {}).get("head"), dict) else None,
        ))
    return rows


def score_posts(rows: list[PostRow]) -> None:
    """Fill in each post's features and score, in place.

    The baseline is per platform, over the posts in this window that have been
    read. A platform with no read posts leaves its posts unscored.
    """
    by_platform: dict[str, list[int]] = defaultdict(list)
    for row in rows:
        if row.interactions is not None:
            by_platform[row.platform].append(row.interactions)
    baseline = {}
    for platform, values in by_platform.items():
        usual = statistics.median(values)
        baseline[platform] = usual if usual > 0 else (sum(values) / len(values) or 1)
    for row in rows:
        row.features = post_insights.features_of(
            text=row.text, format_label=None if row.kind.key == post_kinds.OUTSIDE else row.kind.label,
            author_field=row.author_field,
            image_count=row.image_count, hour=row.local.hour, weekday=row.local.weekday(),
        )
        if row.interactions is not None and row.platform in baseline:
            row.score = row.interactions / baseline[row.platform]


def narrow(rows: list[PostRow], filters: Filters) -> list[PostRow]:
    """Apply the cross-filters (the ones a click on a chart adds)."""
    out = rows
    if filters.sentiment:
        out = [r for r in out if r.features and r.features.sentiment_label == filters.sentiment]
    if filters.word:
        out = [r for r in out if filters.word in post_insights.words(r.text) or f"#{filters.word.lstrip('#')}" in post_insights.hashtags(r.text)]
    if filters.weekday is not None:
        out = [r for r in out if r.local.weekday() == filters.weekday]
    if filters.hour is not None:
        out = [r for r in out if r.local.hour == filters.hour]
    if filters.day is not None:
        out = [r for r in out if r.local.date() == filters.day]
    if filters.post is not None:
        out = [r for r in out if r.id == filters.post]
    if filters.format:
        out = [r for r in out if r.kind.key == filters.format]
    if filters.topic:
        out = [r for r in out if r.topic and r.topic.lower() == filters.topic]
    if filters.emotion:
        out = [r for r in out if r.features and r.features.emotion == filters.emotion]
    return out


# --- Series ---------------------------------------------------------------------------------


def _sum(values) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def bucket_key(local: datetime, granularity: str) -> date:
    day = local.date()
    return day - timedelta(days=day.weekday()) if granularity == "week" else day


def series(rows: list[PostRow], granularity: str = "day") -> dict:
    """Per platform and combined: each metric summed by day (or week) posted.

    Only buckets with posts appear; a gap is a day nothing went out, not a day
    of zero. ``posts`` counts the posts in the bucket.
    """
    buckets: dict[str, dict[date, list[PostRow]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        key = bucket_key(row.local, granularity)
        buckets[row.platform][key].append(row)
        buckets["all"][key].append(row)

    def points(by_day: dict[date, list[PostRow]]) -> list[dict]:
        out = []
        for day in sorted(by_day):
            group = by_day[day]
            point = {"date": day.isoformat(), "posts": len(group)}
            for metric in METRICS:
                point[metric] = _sum(r.number(metric) for r in group)
            out.append(point)
        return out

    return {name: points(by_day) for name, by_day in sorted(buckets.items())}


def detect_spikes(points: list[dict], metric: str) -> list[dict]:
    """Days whose total is far above the usual, by modified z-score.

    Median and MAD, not mean and standard deviation, so one huge day does not
    hide itself by dragging the baseline up. Needs ``SPIKE_MIN_DAYS`` days with
    a number to say anything.
    """
    present = [(p["date"], p[metric], p["posts"]) for p in points if p.get(metric) is not None]
    if len(present) < SPIKE_MIN_DAYS:
        return []
    values = [v for _, v, _ in present]
    median = statistics.median(values)
    mad = statistics.median(abs(v - median) for v in values)
    if mad == 0:
        # More than half the days are identical: fall back to the mean deviation.
        mad = (sum(abs(v - median) for v in values) / len(values)) / 1.2533 or 1
        scale = 0.6745 * 1.2533
    else:
        scale = 0.6745
    spikes = []
    for day, value, posts in present:
        z = scale * (value - median) / mad if mad else 0.0
        if value > median and z >= SPIKE_Z:
            spikes.append({"date": day, "value": value, "posts": posts, "z": round(z, 1),
                           "typical": round(median, 1)})
    return spikes


# --- Best times --------------------------------------------------------------------------------


def best_times(rows: list[PostRow]) -> dict:
    """Weekday x hour: how many posts, and their average score, in local time.

    ``top`` is the three best cells that have at least ``CELL_MIN`` posts.
    Cells with fewer are returned but flagged thin, never called best.
    """
    cells: dict[tuple[int, int], list[float]] = defaultdict(list)
    counts: dict[tuple[int, int], int] = defaultdict(int)
    for row in rows:
        key = (row.local.weekday(), row.local.hour)
        counts[key] += 1
        if row.score is not None:
            cells[key].append(row.score)
    out = []
    for key in sorted(counts):
        scores = cells.get(key, [])
        out.append({
            "weekday": key[0], "hour": key[1], "posts": counts[key],
            "score": round(sum(scores) / len(scores), 2) if scores else None,
            "thin": len(scores) < CELL_MIN,
        })
    ranked = sorted((c for c in out if not c["thin"]), key=lambda c: (-c["score"], c["weekday"], c["hour"]))
    return {"cells": out, "top": ranked[:3], "min_posts": CELL_MIN}


# --- Followers ---------------------------------------------------------------------------------


async def follower_series(session: AsyncSession, filters: Filters, since: datetime, until: datetime) -> dict:
    """Followers per platform per day, and combined.

    The combined line carries each platform's last known count forward, from
    the first day that platform has one, so a platform that starts being read
    later does not make the total look like a jump from nothing.
    """
    query = (
        select(AccountSnapshot)
        .where(AccountSnapshot.day >= to_local(since).date(), AccountSnapshot.day <= to_local(until).date())
        .order_by(AccountSnapshot.day)
    )
    if filters.platforms:
        query = query.where(AccountSnapshot.platform.in_(filters.platforms))
    per: dict[str, dict[date, int]] = defaultdict(dict)
    for snap in (await session.execute(query)).scalars():
        per[snap.platform][snap.day] = snap.followers
    days = sorted({d for by_day in per.values() for d in by_day})
    out = {platform: [{"date": d.isoformat(), "followers": v} for d, v in sorted(by_day.items())]
           for platform, by_day in sorted(per.items())}
    combined, last = [], {}
    for day in days:
        for platform, by_day in per.items():
            if day in by_day:
                last[platform] = by_day[day]
        combined.append({"date": day.isoformat(), "followers": sum(last.values())})
    if len(per) > 1:
        out["all"] = combined
    return out


# --- KPIs ------------------------------------------------------------------------------------


def totals(rows: list[PostRow]) -> dict:
    views = _sum(r.views for r in rows)
    with_views = [r for r in rows if r.views is not None and r.interactions is not None]
    viewed = sum(r.views for r in with_views)
    rate = (sum(r.interactions for r in with_views) / viewed) if viewed else None
    return {
        "posts": len(rows),
        "views": views,
        "reach": _sum(r.reach for r in rows),
        "interactions": _sum(r.interactions for r in rows),
        "engagement_rate": rate,
    }


def change(now_value, before) -> float | None:
    """Fractional change, None where either side is missing or the base is 0."""
    if now_value is None or before in (None, 0):
        return None
    return (now_value - before) / before


async def failure_counts(
    session: AsyncSession, filters: Filters, since: datetime, until: datetime
) -> tuple[int, int]:
    """(posts that failed or went out partly, posts that finished at all)."""
    query = select(ScheduledPost.status, func.count()).where(
        ScheduledPost.scheduled_time >= since,
        ScheduledPost.scheduled_time < until,
        ScheduledPost.status.in_(("posted", "partial", "failed")),
    ).group_by(ScheduledPost.status)
    if filters.kind:
        query = query.where(ScheduledPost.content_type == filters.kind)
    counts = dict((await session.execute(query)).all())
    failed = counts.get("partial", 0) + counts.get("failed", 0)
    return failed, failed + counts.get("posted", 0)


# --- Formats and leaderboards ---------------------------------------------------------------


def format_bars(rows: list[PostRow]) -> list[dict]:
    """Per kind of post: how many, and how they did. Unread posts are counted, not scored."""
    by: dict[str, list[PostRow]] = defaultdict(list)
    for row in rows:
        by[row.kind.key].append(row)
    out = []
    for key, group in by.items():
        scores = [r.score for r in group if r.score is not None]
        read = [r for r in group if r.interactions is not None]
        out.append({
            "key": key, "label": group[0].kind.label, "posts": len(group), "read": len(read),
            "score": round(sum(scores) / len(scores), 2) if scores else None,
            "per_post": round(sum(r.interactions for r in read) / len(read), 1) if read else None,
        })
    out.sort(key=lambda r: (-(r["score"] or 0), -r["posts"], r["label"]))
    return out


def emotion_bars(rows: list[PostRow]) -> list[dict]:
    """Per emotion: how many posts read that way, and how they did. ``neutral`` (no
    emotion stood out) is included, so the others have something to be measured against."""
    by: dict[str, list[PostRow]] = defaultdict(list)
    for row in rows:
        if row.features:
            by[row.features.emotion].append(row)
    out = []
    for key, group in by.items():
        scores = [r.score for r in group if r.score is not None]
        read = [r for r in group if r.interactions is not None]
        out.append({
            "key": key, "label": emotions.ADJECTIVES.get(key, key), "posts": len(group), "read": len(read),
            "score": round(sum(scores) / len(scores), 2) if scores else None,
            "per_post": round(sum(r.interactions for r in read) / len(read), 1) if read else None,
        })
    out.sort(key=lambda r: (r["key"] == emotions.NEUTRAL, -(r["score"] or 0), -r["posts"], r["key"]))
    return out


EXAMPLES_PER_EMOTION = 3
EXAMPLE_CHARS = 220
#: Words shown as the reason for a label; more than this is noise.
TRIGGERS_SHOWN = 6


def emotion_examples(rows: list[PostRow], per: int = EXAMPLES_PER_EMOTION) -> dict[str, list[dict]]:
    """A few posts for each emotion, most interactions first, with the words that
    earned the label.

    The top performers under each label, in the operator's order: most to least
    interactions, a post not read yet (no number, which is not zero) after every
    read one, then the more strongly it carries the feeling, then the newer. They
    are therefore not necessarily the *clearest* cases of a label, which is why
    each one lists the words behind it, so the label can still be checked.
    """
    by: dict[str, list[PostRow]] = defaultdict(list)
    for row in rows:
        if row.features:
            by[row.features.emotion].append(row)
    out: dict[str, list[dict]] = {}
    for key, group in by.items():
        group.sort(key=lambda r: (r.interactions is None, -(r.interactions or 0), -r.features.feelings.get(key, 0.0), -r.id))
        out[key] = [{
            "id": r.id, "platform": r.platform, "posted": r.local.strftime("%b %-d"),
            "text": r.text if len(r.text) <= EXAMPLE_CHARS else r.text[: EXAMPLE_CHARS - 3].rstrip() + "...",
            "words": r.features.triggers.get(key, [])[:TRIGGERS_SHOWN],
            "strength": r.features.feelings.get(key),
            "interactions": r.interactions,
        } for r in group[:per]]
    return out


def _entry(row: PostRow, labels: list[str]) -> post_insights.Entry:
    return post_insights.Entry(labels, row.id, row.platform, row.score, row.interactions, row.posted_at.isoformat())


def leaderboards(hashtag_rows: list[PostRow], topic_rows: list[PostRow]) -> dict:
    """Hashtags across every platform, and Threads' topic tag on its own.

    Threads honours one topic per post rather than hashtags, so its tags are a
    separate board. Hashtags are read from the text each platform was sent,
    which already has the tags the app added.
    """
    return {
        "hashtags": post_insights.leaderboard(_entry(r, [f"#{t.lstrip('#')}" for t in r.tags]) for r in hashtag_rows if r.tags),
        "topics": post_insights.leaderboard(_entry(r, [r.topic]) for r in topic_rows if r.platform == "threads" and r.topic),
    }


# --- The page -----------------------------------------------------------------------------------


def _spark(points: list[dict], metric: str) -> list:
    return [p.get(metric) for p in points]


async def dashboard(session: AsyncSession, filters: Filters, *, granularity: str = "day", metric: str = "interactions", now: datetime | None = None) -> dict:
    """Every widget's data for one set of filters, as JSON-ready dicts."""
    now = now or utcnow()
    since, until = filters.window(now)
    base = filters.without("sentiment", "word", "weekday", "hour", "day", "post", "format", "topic", "emotion")
    rows = await load_posts(session, base, since, until)
    score_posts(rows)
    metric = metric if metric in METRICS else "interactions"

    # Each widget leaves out its own cross-filter, so clicking a slice or a
    # cell does not collapse the widget you clicked.
    def view(*skip: str) -> list[PostRow]:
        return narrow(rows, filters.without(*skip))

    everything = view()
    trend_rows = view("day")
    trend = series(trend_rows, granularity)
    daily_all = series(trend_rows, "day").get("all", [])
    spikes = detect_spikes(trend.get("all", []), metric) if granularity == "day" else []

    previous = None
    if filters.compare:
        length = until - since
        before_rows = await load_posts(session, base, since - length, since)
        score_posts(before_rows)
        previous = totals(narrow(before_rows, filters))
    current = totals(everything)

    failed, finished = await failure_counts(session, base, since, until)
    prior_failed = prior_finished = None
    if filters.compare:
        prior_failed, prior_finished = await failure_counts(session, base, since - (until - since), since)
    followers = await follower_series(session, base, since, until)
    follow_all = followers.get("all") or next(iter(followers.values()), [])

    scored = [(r.features, r.score) for r in everything if r.score is not None and r.features]
    table = post_insights.groups(scored)
    ranked = sorted((r for r in everything if r.score is not None), key=lambda r: -r.score)
    cloud_pool = ranked[: max(1, math.ceil(len(ranked) / 4))] if ranked else []
    sentiment_rows = view("sentiment")
    split = defaultdict(int)
    for r in sentiment_rows:
        split[r.features.sentiment_label] += 1

    return {
        "window": {"since": to_local(since).date().isoformat(), "until": to_local(until - timedelta(seconds=1)).date().isoformat(), "days": max(1, round((until - since).total_seconds() / 86400))},
        "granularity": granularity,
        "metric": metric,
        "kpis": {
            "current": current, "previous": previous,
            "change": {k: change(current[k], previous[k]) for k in ("posts", "views", "reach", "interactions", "engagement_rate")} if previous else {},
            "failed": failed, "finished": finished,
            "failure_rate": (failed / finished) if finished else None,
            "failure_rate_before": ((prior_failed / prior_finished) if prior_finished else None) if filters.compare else None,
            "followers": follow_all[-1]["followers"] if follow_all else None,
            "followers_change": (follow_all[-1]["followers"] - follow_all[0]["followers"]) if len(follow_all) > 1 else None,
            "spark": {m: _spark(daily_all, m) for m in ("views", "reach", "interactions", "posts")} | {"followers": [p["followers"] for p in follow_all]},
        },
        "series": trend,
        "spikes": spikes,
        "mix": [
            {"date": p["date"], **{m: p[m] for m in ("likes", "reposts", "replies", "quotes", "saves")}}
            for p in series(view("day"), granularity).get("all", [])
        ],
        "platforms": _platform_bars(view("day")),
        "followers": followers,
        "sentiment": {"counts": dict(split), "average": round(statistics.fmean(r.sentiment for r in sentiment_rows), 2) if sentiment_rows else None},
        "scatter": [
            {"id": r.id, "platform": r.platform, "length": len(r.text), "score": round(r.score, 2), "views": r.views}
            for r in view() if r.score is not None
        ],
        "works": {feature: [g.as_dict() for g in table[feature]] for feature in post_insights.FEATURE_TITLES if feature in table},
        "feature_titles": post_insights.FEATURE_TITLES,
        "formats": format_bars(view("format")),
        "emotions": emotion_bars(view("emotion")),
        "emotion_examples": emotion_examples(view("emotion")),
        "emotions_available": emotions.available(),
        "emotion_names": emotions.ADJECTIVES,
        "leaderboards": leaderboards(view("word"), view("topic")) | {
            "threads_selected": not filters.platforms or "threads" in filters.platforms,
        },
        "times": best_times(view("weekday", "hour")),
        "words": post_insights.word_cloud(
            [(r.text, r.sentiment) for r in narrow(cloud_pool, filters.without("word"))]
        ),
        "hashtags": post_insights.top_hashtags(r.text for r in narrow(cloud_pool, filters.without("word"))),
        "counts": {"posts": len(everything), "read": sum(1 for r in everything if r.read), "unscored": sum(1 for r in everything if r.score is None)},
        "options": {
            "platforms": [{"key": k, "name": c.display_name} for k, c in registry.ADAPTERS.items() if getattr(c, "supports_metrics", False)],
            "kinds": sorted({r.content_type for r in rows if r.content_type}),
            "formats": sorted({(r.kind.key, r.kind.label) for r in rows}),
            "fields": sorted({r.author_field for r in rows if r.author_field}),
        },
    }


def _platform_bars(rows: list[PostRow]) -> list[dict]:
    by: dict[str, list[PostRow]] = defaultdict(list)
    for r in rows:
        by[r.platform].append(r)
    out = []
    for platform, group in sorted(by.items()):
        scores = [r.score for r in group if r.score is not None]
        read = [r for r in group if r.interactions is not None]
        out.append({
            "platform": platform, "posts": len(group), "read": len(read),
            # Raw interactions per post: platforms count different things (a
            # Reddit score, a Bluesky like), so this is a comparison of what
            # each gives you, and the page labels it so.
            "per_post": round(sum(r.interactions for r in read) / len(read), 1) if read else None,
            "score": round(sum(scores) / len(scores), 2) if scores else None,
            "interactions": _sum(r.interactions for r in group),
            "views": _sum(r.views for r in group),
        })
    return out


# --- Posts (the drill-down) ----------------------------------------------------------------------


def post_dict(row: PostRow, table: dict, *, reasons: bool = True) -> dict:
    return {
        "id": row.id, "platform": row.platform,
        "posted": row.local.strftime("%b %d, %Y %-I:%M %p"), "date": row.local.date().isoformat(),
        "text": row.text, "permalink": row.permalink, "type": row.content_type, "origin": row.origin,
        "format": {"key": row.kind.key, "label": row.kind.label}, "tags": list(row.tags), "topic": row.topic,
        "thread_posts": row.parts,
        "first_post": (sum((row.head or {}).get(k) or 0 for k in ("likes", "reposts", "replies", "quotes")) if row.head else None),
        "field": row.author_field, "images": row.image_count,
        "read": row.read, "likes": row.likes, "reposts": row.reposts, "replies": row.replies,
        "quotes": row.quotes, "views": row.views, "saves": row.saves, "reach": row.reach,
        "interactions": row.interactions,
        "score": round(row.score, 2) if row.score is not None else None,
        "sentiment": round(row.sentiment, 2),
        "tone": row.features.sentiment_label if row.features else None,
        "emotion": {"key": row.features.emotion, "label": emotions.ADJECTIVES.get(row.features.emotion, row.features.emotion)} if row.features else None,
        "feelings": dict(list(row.features.feelings.items())[:3]) if row.features else {},
        "emotion_words": row.features.triggers.get(row.features.emotion, [])[:TRIGGERS_SHOWN] if row.features else [],
        "also_feels": [k for k, v in row.features.feelings.items() if k != row.features.emotion and v >= emotions.MIN_STRENGTH][:2] if row.features else [],
        "reasons": post_insights.reasons(row.features, table) if reasons and row.features and (row.score or 0) >= 1 else [],
    }


async def posts(session: AsyncSession, filters: Filters, *, sort: str = "score", now: datetime | None = None, limit: int = POST_LIMIT) -> list[dict]:
    """The posts behind whatever was clicked: best score first, or newest, or most
    interactions (raw, a post not read yet last)."""
    now = now or utcnow()
    since, until = filters.window(now)
    base = filters.without("sentiment", "word", "weekday", "hour", "day", "post", "format", "topic", "emotion")
    rows = await load_posts(session, base, since, until)
    score_posts(rows)
    table = post_insights.groups((r.features, r.score) for r in rows if r.score is not None)
    chosen = narrow(rows, filters)
    if sort == "newest":
        chosen.sort(key=lambda r: r.posted_at, reverse=True)
    elif sort == "interactions":
        chosen.sort(key=lambda r: (r.interactions is None, -(r.interactions or 0), -r.id))
    else:
        chosen.sort(key=lambda r: (r.score is None, -(r.score or 0), -r.id))
    return [post_dict(r, table) for r in chosen[:limit]]


async def growth_for(session: AsyncSession, post_ids: list[int]) -> dict[int, list[dict]]:
    """Each post's readings in order: how fast it climbed between checkpoints.

    "Refresh now" readings (checkpoint 0) are left out -- they sit between
    checkpoints and would make a climb look like a wobble.
    """
    if not post_ids:
        return {}
    query = (
        select(EngagementSnapshot)
        .where(EngagementSnapshot.published_post_id.in_(post_ids), EngagementSnapshot.checkpoint > 0)
        .order_by(EngagementSnapshot.published_post_id, EngagementSnapshot.checkpoint)
    )
    out: dict[int, list[dict]] = defaultdict(list)
    for snap in (await session.execute(query)).scalars():
        out[snap.published_post_id].append({"checkpoint": snap.checkpoint, "interactions": snap.interactions, "views": snap.views})
    return dict(out)
