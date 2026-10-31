"""What the dashboard reads. Read-only: nothing here writes.

Every figure says what it is built from, because the two kinds of reading must not be mixed
(README): YouTube's ``daily`` rows are that day's numbers and are summed over a period; a
``cumulative`` row is a running total and only its latest value means anything. A day Google
did not report had no activity, so in a channel total it counts as nothing; it is never stored.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection

#: The period choices: query value -> (label, days; None = everything).
PERIODS: dict[str, tuple[str, int | None]] = {
    "7": ("7 days", 7), "28": ("28 days", 28), "90": ("90 days", 90), "365": ("12 months", 365), "all": ("All time", None),
}
DEFAULT_PERIOD = "28"
#: Platforms the posting app posts to, in a fixed order so each keeps its colour and place.
PLATFORMS = ("bluesky", "mastodon", "threads", "facebook", "instagram")


def period_key(value: str | None) -> str:
    return value if value in PERIODS else DEFAULT_PERIOD


@dataclass
class Window:
    """The days a page covers: ``start``..``end`` inclusive, and the same length just before.

    ``key`` is a period ("28", "all") or "era", whose ``name`` is then the era's.
    """
    key: str
    start: date
    end: date
    name: str = ""

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    @property
    def label(self) -> str:
        """What the window is called: "28 days", or the era's name."""
        return self.name if self.key == "era" else PERIODS[self.key][0]

    @property
    def length_label(self) -> str:
        """How long it is, for "vs the ... before"."""
        return f"{self.days} days" if self.key == "era" else PERIODS[self.key][0]

    @property
    def previous(self) -> Window | None:
        if self.key == "all":
            return None
        return Window(self.key, self.start - timedelta(days=self.days), self.start - timedelta(days=1), self.name)


def window(key: str, first: date | None, last: date | None) -> Window | None:
    """The chosen period, ending on the last day there are numbers for; None when there are none."""
    if last is None:
        return None
    days = PERIODS[key][1]
    start = (first or last) if days is None else last - timedelta(days=days - 1)
    return Window(key, start, last)


def era_window(era, first: date | None, last: date | None) -> Window | None:
    """An era as a window, cut to the days there are numbers for; None when it has none."""
    if last is None:
        return None
    start, end = max(era.start, first or era.start), min(era.end or last, last)
    if end < start:
        return None
    return Window("era", start, end, era.name)


# ---- YouTube ------------------------------------------------------------------


async def youtube_account(conn: AsyncConnection) -> dict[str, Any] | None:
    row = (await conn.execute(text(
        "SELECT a.id, a.handle, a.external_id FROM account a JOIN source s ON s.id = a.source_id "
        "WHERE s.name = 'youtube' ORDER BY a.id LIMIT 1"))).first()
    if row is None:
        return None
    snap = (await conn.execute(text(
        "SELECT followers, posts_count, taken_at FROM account_snapshot WHERE account_id = :a ORDER BY taken_at DESC LIMIT 1"),
        {"a": row.id})).first()
    span = (await conn.execute(text(
        "SELECT MIN(i.reading_date), MAX(i.reading_date) FROM item_snapshot i JOIN content_item c ON c.id = i.content_item_id "
        "WHERE c.account_id = :a AND i.basis = 'daily'"), {"a": row.id})).first()
    return {"id": row.id, "handle": row.handle, "channel_id": row.external_id,
            "subscribers": snap.followers if snap else None, "videos": snap.posts_count if snap else None,
            "read_at": snap.taken_at if snap else None, "first_day": span[0], "last_day": span[1]}


_DAILY = ("FROM item_snapshot i JOIN content_item c ON c.id = i.content_item_id "
          "LEFT JOIN youtube_item_snapshot y ON y.item_snapshot_id = i.id "
          "WHERE c.account_id = :a AND i.basis = 'daily' AND i.reading_date BETWEEN :s AND :e")


@dataclass
class Totals:
    views: int = 0
    minutes: float = 0.0
    gained: int = 0
    lost: int = 0
    likes: int = 0
    comments: int = 0
    shares: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)  # views by kind

    @property
    def hours(self) -> float:
        return self.minutes / 60

    @property
    def net_subscribers(self) -> int:
        return self.gained - self.lost


async def youtube_totals(conn: AsyncConnection, account_id: int, w: Window | None, item_id: int | None = None) -> Totals:
    t = Totals()
    if w is None:
        return t
    rows = await conn.execute(text(
        "SELECT c.kind, SUM(i.views) v, SUM(y.watch_time_minutes) m, SUM(y.subscribers_gained) g, SUM(y.subscribers_lost) l, "
        f"SUM(i.likes) lk, SUM(i.comments) cm, SUM(i.shares) sh {_DAILY}" + (" AND c.id = :i" if item_id else "")
        + " GROUP BY c.kind"), {"a": account_id, "s": w.start, "e": w.end, "i": item_id})
    for r in rows:
        t.views += int(r.v or 0)
        t.minutes += float(r.m or 0)
        t.gained += int(r.g or 0)
        t.lost += int(r.l or 0)
        t.likes += int(r.lk or 0)
        t.comments += int(r.cm or 0)
        t.shares += int(r.sh or 0)
        t.by_kind[r.kind] = t.by_kind.get(r.kind, 0) + int(r.v or 0)
    return t


async def youtube_daily(conn: AsyncConnection, account_id: int, w: Window, item_id: int | None = None) -> dict[date, dict[str, float]]:
    """Per day: views by kind, and watch minutes. Days Google left out are absent here."""
    rows = await conn.execute(text(
        f"SELECT i.reading_date d, c.kind, SUM(i.views) v, SUM(y.watch_time_minutes) m {_DAILY}"
        + (" AND c.id = :i" if item_id else "") + " GROUP BY i.reading_date, c.kind"),
        {"a": account_id, "s": w.start, "e": w.end, "i": item_id})
    out: dict[date, dict[str, float]] = {}
    for r in rows:
        day = out.setdefault(r.d, {})
        day[r.kind] = day.get(r.kind, 0) + int(r.v or 0)
        day["minutes"] = day.get("minutes", 0) + float(r.m or 0)
    return out


def buckets(w: Window) -> tuple[str, list[tuple[date, date]]]:
    """How a period is drawn: by day up to 120 days, by week up to two years, else by month."""
    if w.days <= 120:
        unit, step = "day", None
    elif w.days <= 730:
        unit, step = "week", 7
    else:
        unit, step = "month", None
    out: list[tuple[date, date]] = []
    if unit == "day":
        out = [(w.start + timedelta(days=n),) * 2 for n in range(w.days)]
    elif unit == "week":
        # Weeks that end on the last day, so the latest point is a whole week.
        end = w.end
        while end >= w.start:
            out.append((max(end - timedelta(days=step - 1), w.start), end))
            end -= timedelta(days=step)
        out.reverse()
    else:
        first = date(w.start.year, w.start.month, 1)
        while first <= w.end:
            nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
            out.append((max(first, w.start), min(nxt - timedelta(days=1), w.end)))
            first = nxt
    return unit, out


def bucketed(daily: dict[date, dict[str, float]], spans: list[tuple[date, date]], key: str) -> list[float]:
    """Sums ``key`` over each span; a day with no row adds nothing."""
    values = []
    for start, end in spans:
        total, day = 0.0, start
        while day <= end:
            total += daily.get(day, {}).get(key, 0)
            day += timedelta(days=1)
        values.append(total)
    return values


async def latest_cumulative(conn: AsyncConnection, account_ids: list[int]) -> dict[int, Any]:
    """Each item's latest running totals (views, likes, comments, ...), by content_item id."""
    if not account_ids:
        return {}
    rows = await conn.execute(text(
        "SELECT s.content_item_id, s.views, s.likes, s.comments, s.reposts, s.quotes, s.saves, s.checkpoint, s.taken_at "
        "FROM item_snapshot s JOIN content_item c ON c.id = s.content_item_id "
        "JOIN (SELECT i.content_item_id, MAX(i.taken_at) t FROM item_snapshot i JOIN content_item c2 ON c2.id = i.content_item_id "
        "      WHERE i.basis = 'cumulative' AND c2.account_id IN :accts GROUP BY i.content_item_id) m "
        "  ON m.content_item_id = s.content_item_id AND m.t = s.taken_at "
        "WHERE s.basis = 'cumulative' AND c.account_id IN :accts").bindparams(bindparam("accts", expanding=True)),
        {"accts": account_ids})
    return {r.content_item_id: r for r in rows}


async def youtube_videos(conn: AsyncConnection, account_id: int, w: Window | None) -> list[dict[str, Any]]:
    """Every video with its lifetime counts and its numbers in the period."""
    items = (await conn.execute(text(
        "SELECT c.id, c.external_id, c.title, c.kind, c.published_at, c.duration_seconds, c.availability, "
        "  (SELECT MAX(s.taken_at) FROM traffic_snapshot t JOIN item_snapshot s ON s.id = t.item_snapshot_id "
        "   WHERE s.content_item_id = c.id) detail_at "
        "FROM content_item c WHERE c.account_id = :a"), {"a": account_id})).all()
    period: dict[int, Any] = {}
    if w is not None:
        rows = await conn.execute(text(
            f"SELECT c.id, SUM(i.views) v, SUM(y.watch_time_minutes) m, SUM(y.subscribers_gained) g, SUM(i.likes) lk {_DAILY} "
            "GROUP BY c.id"), {"a": account_id, "s": w.start, "e": w.end})
        period = {r.id: r for r in rows}
    lifetime = await latest_cumulative(conn, [account_id])
    out = []
    for c in items:
        p, life = period.get(c.id), lifetime.get(c.id)
        out.append({
            "id": c.id, "key": c.external_id, "title": c.title or c.external_id, "kind": c.kind, "published": c.published_at,
            "duration": c.duration_seconds, "availability": c.availability, "detail_at": c.detail_at,
            "views": int(p.v or 0) if p else 0, "hours": float(p.m or 0) / 60 if p else 0.0,
            "gained": int(p.g or 0) if p else 0, "likes": int(p.lk or 0) if p else 0,
            "lifetime_views": life.views if life else None, "lifetime_likes": life.likes if life else None,
            "lifetime_comments": life.comments if life else None,
        })
    return out


async def youtube_video(conn: AsyncConnection, account_id: int, key: str) -> dict[str, Any] | None:
    c = (await conn.execute(text(
        "SELECT id, external_id, title, kind, published_at, duration_seconds, availability, url FROM content_item "
        "WHERE account_id = :a AND external_id = :k"), {"a": account_id, "k": key})).first()
    if c is None:
        return None
    life = (await latest_cumulative(conn, [account_id])).get(c.id)
    span = (await conn.execute(text(
        "SELECT MIN(reading_date), MAX(reading_date) FROM item_snapshot WHERE content_item_id = :i AND basis = 'daily'"),
        {"i": c.id})).first()

    async def latest_with(table: str, where: str = "") -> int | None:
        return (await conn.execute(text(
            f"SELECT s.id FROM item_snapshot s JOIN {table} t ON t.item_snapshot_id = s.id "
            f"WHERE s.content_item_id = :i {where} ORDER BY s.taken_at DESC LIMIT 1"), {"i": c.id})).scalar()

    sources_at = await latest_with("traffic_snapshot", "AND t.referrer = ''")
    sites_at = await latest_with("traffic_snapshot", "AND t.referrer <> ''")
    terms_at = await latest_with("search_term_snapshot")
    curve_at = await latest_with("youtube_retention_point")
    sources = (await conn.execute(text(
        "SELECT source_type, views, watch_time_minutes FROM traffic_snapshot WHERE item_snapshot_id = :s AND referrer = '' "
        "ORDER BY views DESC"), {"s": sources_at})).all() if sources_at else []
    sites = (await conn.execute(text(
        "SELECT referrer, views FROM traffic_snapshot WHERE item_snapshot_id = :s AND referrer <> '' ORDER BY views DESC LIMIT 25"),
        {"s": sites_at})).all() if sites_at else []
    terms = (await conn.execute(text(
        "SELECT term, views FROM search_term_snapshot WHERE item_snapshot_id = :s ORDER BY views DESC LIMIT 25"),
        {"s": terms_at})).all() if terms_at else []
    curve = (await conn.execute(text(
        "SELECT elapsed_ratio, audience_watch_ratio, relative_retention_performance FROM youtube_retention_point "
        "WHERE item_snapshot_id = :s ORDER BY elapsed_ratio"), {"s": curve_at})).all() if curve_at else []
    read_at = {}
    for name, sid in (("sources", sources_at), ("sites", sites_at), ("terms", terms_at), ("curve", curve_at)):
        if sid:
            read_at[name] = (await conn.execute(text("SELECT taken_at FROM item_snapshot WHERE id = :s"), {"s": sid})).scalar()
    return {"id": c.id, "key": c.external_id, "title": c.title or c.external_id, "kind": c.kind, "published": c.published_at,
            "duration": c.duration_seconds, "availability": c.availability,
            "url": c.url or f"https://www.youtube.com/watch?v={c.external_id}",
            "lifetime": life, "first_day": span[0], "last_day": span[1],
            "sources": sources, "sites": sites, "terms": terms, "curve": curve, "read_at": read_at}


# ---- The posting app ------------------------------------------------------------


async def platform_accounts(conn: AsyncConnection) -> dict[str, int]:
    """The posting app's accounts, by platform."""
    rows = await conn.execute(text(
        "SELECT s.name, a.id FROM account a JOIN source s ON s.id = a.source_id WHERE a.external_id LIKE 'posting:%'"))
    return {r.name: r.id for r in rows}


def platform_order(names: list[str] | set[str]) -> list[str]:
    known = [p for p in PLATFORMS if p in names]
    return known + sorted(set(names) - set(known))


async def followers(conn: AsyncConnection, account_ids: dict[str, int], since: date) -> dict[str, list[tuple[date, int]]]:
    """Each platform's follower count by day from ``since`` (oldest first)."""
    out: dict[str, list[tuple[date, int]]] = {}
    for name, account_id in account_ids.items():
        rows = await conn.execute(text(
            "SELECT reading_date, followers FROM account_snapshot WHERE account_id = :a AND reading_date >= :d "
            "AND followers IS NOT NULL ORDER BY reading_date"), {"a": account_id, "d": since})
        out[name] = [(r.reading_date, int(r.followers)) for r in rows]
    return out


async def posts(conn: AsyncConnection, account_ids: dict[str, int], start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Posts published in [start, end), with their latest engagement and the text that was sent."""
    if not account_ids:
        return []
    by_id = {v: k for k, v in account_ids.items()}
    rows = (await conn.execute(text(
        "SELECT c.id, c.account_id, c.kind, c.url, c.published_at, c.availability, "
        "  (SELECT t.body FROM content_text t WHERE t.content_item_id = c.id ORDER BY t.fetched_at DESC LIMIT 1) body "
        "FROM content_item c WHERE c.account_id IN :accts AND c.published_at >= :s AND c.published_at < :e "
        "ORDER BY c.published_at DESC").bindparams(bindparam("accts", expanding=True)),
        {"accts": list(account_ids.values()), "s": start, "e": end})).all()
    latest = await latest_cumulative(conn, list(account_ids.values()))
    out = []
    for r in rows:
        e = latest.get(r.id)
        likes, replies, reposts = (e.likes, e.comments, e.reposts) if e else (None, None, None)
        out.append({"id": r.id, "platform": by_id[r.account_id], "kind": r.kind, "url": r.url, "published": r.published_at,
                    "removed": r.availability == "removed", "text": r.body or "",
                    "likes": likes, "replies": replies, "reposts": reposts, "views": e.views if e else None,
                    "checkpoint": e.checkpoint if e else None,
                    "engagement": sum(v or 0 for v in (likes, replies, reposts)) if e else None})
    return out


def platform_summary(items: list[dict[str, Any]], names: list[str]) -> list[dict[str, Any]]:
    """Per platform: posts, and the typical (median) likes, replies and reposts a post ends up with."""
    out = []
    for name in names:
        mine = [p for p in items if p["platform"] == name]
        read = [p for p in mine if p["engagement"] is not None]

        def mid(key: str) -> float | None:
            values = [p[key] for p in read if p[key] is not None]
            return median(values) if values else None

        out.append({"platform": name, "posts": len(mine), "read": len(read), "likes": mid("likes"),
                    "replies": mid("replies"), "reposts": mid("reposts"), "engagement": mid("engagement"),
                    "total": sum(p["engagement"] or 0 for p in read)})
    return out


# ---- The pulls (admin page) -------------------------------------------------------------


async def pull_status(conn: AsyncConnection) -> dict[str, Any]:
    complete = {r.name: r.updated_at for r in await conn.execute(text(
        "SELECT s.name, c.updated_at FROM pull_cursor c JOIN source s ON s.id = c.source_id WHERE c.stream = 'complete'"))}
    runs: dict[str, list[Any]] = {}
    for name in ("posting", "youtube"):
        runs[name] = (await conn.execute(text(
            "SELECT SUBSTRING_INDEX(r.batch_key, ':', 1) step, r.status, r.started_at, r.finished_at, r.error "
            "FROM reading_run r JOIN source s ON s.id = r.source_id WHERE s.name = :n ORDER BY r.id DESC LIMIT 12"),
            {"n": name})).all()
    requests = (await conn.execute(text(
        "SELECT source, requested_at, taken_at FROM pull_request ORDER BY id DESC LIMIT 5"))).all()
    return {"complete": complete, "runs": runs, "requests": requests}


async def counts(conn: AsyncConnection) -> list[tuple[str, int]]:
    """How much is stored, in words the operator can check against the source apps."""
    queries = (
        ("YouTube videos", "SELECT COUNT(*) FROM content_item c JOIN account a ON a.id = c.account_id JOIN source s ON s.id = a.source_id WHERE s.name = 'youtube'"),
        ("YouTube Shorts", "SELECT COUNT(*) FROM content_item c JOIN account a ON a.id = c.account_id JOIN source s ON s.id = a.source_id WHERE s.name = 'youtube' AND c.kind = 'short'"),
        ("YouTube daily rows", "SELECT COUNT(*) FROM item_snapshot i JOIN content_item c ON c.id = i.content_item_id JOIN account a ON a.id = c.account_id JOIN source s ON s.id = a.source_id WHERE s.name = 'youtube' AND i.basis = 'daily'"),
        ("YouTube videos with traffic detail", "SELECT COUNT(DISTINCT s.content_item_id) FROM traffic_snapshot t JOIN item_snapshot s ON s.id = t.item_snapshot_id"),
        ("YouTube videos with a retention curve", "SELECT COUNT(DISTINCT s.content_item_id) FROM youtube_retention_point r JOIN item_snapshot s ON s.id = r.item_snapshot_id"),
        ("Posting app posts", "SELECT COUNT(*) FROM content_item WHERE post_ref IS NOT NULL"),
        ("Posting app engagement readings", "SELECT COUNT(*) FROM item_snapshot WHERE source_ref LIKE 'posting:engagement:%'"),
        ("Daily follower and subscriber counts (all accounts)", "SELECT COUNT(*) FROM account_snapshot WHERE reading_date IS NOT NULL"),
    )
    return [(label, int((await conn.execute(text(sql))).scalar() or 0)) for label, sql in queries]
