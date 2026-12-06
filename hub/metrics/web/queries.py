"""What the dashboard reads. Read-only: nothing here writes.

Every figure says what it is built from, because the two kinds of reading must not be mixed
(README): YouTube's ``daily`` rows are that day's numbers and are summed over a period; a
``cumulative`` row is a running total and only its latest value means anything. A day Google
did not report had no activity, so in a channel total it counts as nothing; it is never stored.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection

from hub.core import mount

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
        "WHERE c.account_id = :a AND i.basis = 'daily' AND i.views IS NOT NULL"), {"a": row.id})).first()
    return {"id": row.id, "handle": row.handle, "channel_id": row.external_id,
            "subscribers": snap.followers if snap else None, "videos": snap.posts_count if snap else None,
            "read_at": snap.taken_at if snap else None, "first_day": span[0], "last_day": span[1]}


_DAILY = ("FROM item_snapshot i JOIN content_item c ON c.id = i.content_item_id "
          "LEFT JOIN youtube_item_snapshot y ON y.item_snapshot_id = i.id "
          "WHERE c.account_id = :a AND i.basis = 'daily' AND i.reading_date BETWEEN :s AND :e")


#: Impressions, and the clicks they became, for a SUM over daily rows. The rate is clicks over the
#: impressions that came with a rate (``rated``), so a day with impressions and no rate does not
#: pull it down.
_REACH = ("SUM(i.impressions) imp, SUM(CASE WHEN y.impressions_ctr IS NOT NULL THEN i.impressions END) rated, "
          "SUM(i.impressions * y.impressions_ctr) clk")


@dataclass
class Totals:
    views: int = 0
    minutes: float = 0.0
    gained: int = 0
    lost: int = 0
    likes: int = 0
    comments: int = 0
    shares: int = 0
    #: Thumbnail impressions, and the clicks they became (impressions x Google's rate, summed),
    #: over the days the reach report has; 0 before it has any.
    impressions: int = 0
    rated: int = 0
    clicks: float = 0.0
    by_kind: dict[str, int] = field(default_factory=dict)  # views by kind

    @property
    def hours(self) -> float:
        return self.minutes / 60

    @property
    def net_subscribers(self) -> int:
        return self.gained - self.lost

    @property
    def ctr(self) -> float | None:
        """Click-through as a share of impressions; None with no impressions."""
        return self.clicks / self.rated if self.rated else None


async def youtube_totals(conn: AsyncConnection, account_id: int, w: Window | None, item_id: int | None = None) -> Totals:
    t = Totals()
    if w is None:
        return t
    rows = await conn.execute(text(
        "SELECT c.kind, SUM(i.views) v, SUM(y.watch_time_minutes) m, SUM(y.subscribers_gained) g, SUM(y.subscribers_lost) l, "
        f"SUM(i.likes) lk, SUM(i.comments) cm, SUM(i.shares) sh, {_REACH} {_DAILY}" + (" AND c.id = :i" if item_id else "")
        + " GROUP BY c.kind"), {"a": account_id, "s": w.start, "e": w.end, "i": item_id})
    for r in rows:
        t.views += int(r.v or 0)
        t.minutes += float(r.m or 0)
        t.gained += int(r.g or 0)
        t.lost += int(r.l or 0)
        t.likes += int(r.lk or 0)
        t.comments += int(r.cm or 0)
        t.shares += int(r.sh or 0)
        t.impressions += int(r.imp or 0)
        t.rated += int(r.rated or 0)
        t.clicks += float(r.clk or 0)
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


#: How a chart can be summed: query value -> label. "" (auto) picks by the length of the period.
UNITS = {"day": "Day", "week": "Week", "month": "Month", "quarter": "Quarter", "year": "Year"}


def unit_key(value: str | None) -> str:
    return value if value in UNITS else ""


def auto_unit(w: Window) -> str:
    """By day up to 120 days, by week up to two years, else by month."""
    return "day" if w.days <= 120 else ("week" if w.days <= 730 else "month")


def _calendar(unit: str, first: date) -> tuple[date, date]:
    """The whole month, quarter or year that contains ``first``."""
    if unit == "year":
        return date(first.year, 1, 1), date(first.year, 12, 31)
    size = 3 if unit == "quarter" else 1
    month = first.month - (first.month - 1) % size
    start = date(first.year, month, 1)
    after = month + size
    nxt = date(first.year + (after > 12), (after - 1) % 12 + 1, 1)
    return start, nxt - timedelta(days=1)


def buckets(w: Window, unit: str = "") -> tuple[str, list[tuple[date, date]]]:
    """How a period is drawn, as (unit, [(first day, last day)]). ``unit`` is a choice from UNITS,
    or "" for ``auto_unit``. Weeks end on the last day, so the latest point is a whole week; a
    month, quarter or year is the calendar one, cut to the period at either end."""
    unit = unit if unit in UNITS else auto_unit(w)
    out: list[tuple[date, date]] = []
    if unit == "day":
        out = [(w.start + timedelta(days=n),) * 2 for n in range(w.days)]
    elif unit == "week":
        end = w.end
        while end >= w.start:
            out.append((max(end - timedelta(days=6), w.start), end))
            end -= timedelta(days=7)
        out.reverse()
    else:
        first = w.start
        while first <= w.end:
            _, last = _calendar(unit, first)
            out.append((first, min(last, w.end)))
            first = last + timedelta(days=1)
    return unit, out


def bucket_labels(unit: str, spans: list[tuple[date, date]]) -> tuple[list[str], list[str]]:
    """(full labels for the tooltip and table, short ones for the axis). A calendar bucket the
    period cuts short says so, since its total is for part of a month, quarter or year."""
    def day(d: date, year: bool = True) -> str:
        return f"{d:%b} {d.day}" + (f", {d.year}" if year else "")

    years = spans[0][0].year != spans[-1][1].year if spans else False
    full, short = [], []
    for a, b in spans:
        if unit == "day":
            full.append(day(a))
            short.append(day(b, years))
        elif unit == "week":
            full.append(f"Week to {day(b)}")
            short.append(day(b, years))
        else:
            whole = _calendar(unit, a)
            part = " (part)" if (a, b) != whole else ""
            if unit == "month":
                full.append(f"{a:%B %Y}{part}")
                short.append(f"{a:%b %Y}")
            elif unit == "quarter":
                name = f"Q{(a.month - 1) // 3 + 1} {a.year}"
                full.append(name + part)
                short.append(name)
            else:
                full.append(f"{a.year}{part}")
                short.append(str(a.year))
    return full, short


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


def bucket_last(points: list[tuple[date, int]], spans: list[tuple[date, date]]) -> list[float | None]:
    """A running count (followers) at the end of each span: its last reading on or before the span's
    last day. These are not summed, since a count of followers added up over a week means nothing.
    None where nothing had been read by then."""
    values: list[float | None] = []
    i, last = 0, None
    pts = sorted(points)
    for _, end in spans:
        while i < len(pts) and pts[i][0] <= end:
            last = pts[i][1]
            i += 1
        values.append(float(last) if last is not None else None)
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
            f"SELECT c.id, SUM(i.views) v, SUM(y.watch_time_minutes) m, SUM(y.subscribers_gained) g, SUM(i.likes) lk, {_REACH} {_DAILY} "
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
            "impressions": int(p.imp or 0) if p else 0,
            "ctr": float(p.clk) / int(p.rated) if p and p.rated else None,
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
        "SELECT MIN(reading_date), MAX(reading_date) FROM item_snapshot WHERE content_item_id = :i AND basis = 'daily' "
        "AND views IS NOT NULL"),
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
        "ORDER BY views DESC NULLS LAST"), {"s": sources_at})).all() if sources_at else []
    sites = (await conn.execute(text(
        "SELECT referrer, views FROM traffic_snapshot WHERE item_snapshot_id = :s AND referrer <> '' ORDER BY views DESC NULLS LAST LIMIT 25"),
        {"s": sites_at})).all() if sites_at else []
    terms = (await conn.execute(text(
        "SELECT term, views FROM search_term_snapshot WHERE item_snapshot_id = :s ORDER BY views DESC NULLS LAST LIMIT 25"),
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


async def video_metrics(conn: AsyncConnection, account_id: int) -> list[dict[str, Any]]:
    """Every video with all its daily numbers added up: what the length and title analyses compare.

    ``avp`` is the average percentage viewed, weighted by each day's views; ``views_28`` the views in
    the first 28 days after publishing (the same stretch of life for every video, so an old video
    does not beat a new one just by being old). A day Google left out is nothing, as everywhere."""
    rows = await conn.execute(text(
        "SELECT c.id, c.external_id, c.title, c.kind, c.published_at, c.duration_seconds, "
        "  SUM(i.views) views, SUM(i.likes) likes, SUM(i.comments) comments, SUM(i.shares) shares, "
        "  SUM(y.watch_time_minutes) minutes, SUM(y.subscribers_gained) gained, SUM(y.subscribers_lost) lost, "
        "  SUM(CASE WHEN y.average_view_percentage IS NOT NULL THEN y.average_view_percentage * i.views END) "
        "    / NULLIF(SUM(CASE WHEN y.average_view_percentage IS NOT NULL THEN i.views END), 0) avp, "
        "  SUM(CASE WHEN i.reading_date < CAST(c.published_at AS date) + 28 THEN i.views END) views_28, "
        f"  {_REACH} "
        "FROM content_item c LEFT JOIN item_snapshot i ON i.content_item_id = c.id AND i.basis = 'daily' "
        "LEFT JOIN youtube_item_snapshot y ON y.item_snapshot_id = i.id "
        "WHERE c.account_id = :a AND c.published_at IS NOT NULL GROUP BY c.id"), {"a": account_id})
    return [{
        "id": r.id, "key": r.external_id, "title": r.title or r.external_id, "kind": r.kind, "published": r.published_at,
        "duration": r.duration_seconds, "views": int(r.views or 0), "likes": int(r.likes or 0), "comments": int(r.comments or 0),
        "shares": int(r.shares or 0), "minutes": float(r.minutes or 0), "subs": int(r.gained or 0) - int(r.lost or 0),
        "avp": float(r.avp) if r.avp is not None else None, "views_28": int(r.views_28 or 0),
        "impressions": int(r.imp or 0), "rated": int(r.rated or 0), "clicks": float(r.clk or 0),
    } for r in rows]


async def retention_curves(conn: AsyncConnection, account_id: int) -> dict[int, list[tuple[float, float]]]:
    """Each video's latest audience-retention curve: [(share of the video elapsed, share of the
    starting audience still watching)], by content_item id."""
    rows = await conn.execute(text(
        "SELECT s.content_item_id, r.elapsed_ratio, r.audience_watch_ratio FROM youtube_retention_point r "
        "JOIN item_snapshot s ON s.id = r.item_snapshot_id "
        "JOIN content_item c ON c.id = s.content_item_id "
        "JOIN (SELECT s2.content_item_id, MAX(s2.taken_at) t FROM item_snapshot s2 "
        "      JOIN youtube_retention_point r2 ON r2.item_snapshot_id = s2.id GROUP BY s2.content_item_id) m "
        "  ON m.content_item_id = s.content_item_id AND m.t = s.taken_at "
        "WHERE c.account_id = :a AND r.audience_watch_ratio IS NOT NULL ORDER BY s.content_item_id, r.elapsed_ratio"),
        {"a": account_id})
    out: dict[int, list[tuple[float, float]]] = {}
    for r in rows:
        out.setdefault(r.content_item_id, []).append((float(r.elapsed_ratio), float(r.audience_watch_ratio)))
    return out


# ---- The posting app ------------------------------------------------------------


async def platform_accounts(conn: AsyncConnection) -> dict[str, int]:
    """The posting app's accounts, by platform."""
    rows = await conn.execute(text(
        "SELECT s.name, a.id FROM account a JOIN source s ON s.id = a.source_id WHERE a.external_id LIKE 'posting:%'"))
    return {r.name: r.id for r in rows}


def platform_order(names: list[str] | set[str]) -> list[str]:
    known = [p for p in PLATFORMS if p in names]
    return known + sorted(set(names) - set(known))


async def first_post_day(conn: AsyncConnection, tz) -> date | None:
    """The local day of the first posting-app post stored: where "All time" starts on the Posts page."""
    first = (await conn.execute(text(
        "SELECT MIN(c.published_at) FROM content_item c JOIN account a ON a.id = c.account_id "
        "WHERE a.external_id LIKE 'posting:%' AND c.published_at IS NOT NULL"))).scalar()
    if first is None:
        return None
    from datetime import UTC
    return first.replace(tzinfo=UTC).astimezone(tz).date()


async def followers(conn: AsyncConnection, account_ids: dict[str, int], since: date) -> dict[str, list[tuple[date, int]]]:
    """Each platform's follower count by day from ``since`` (oldest first)."""
    out: dict[str, list[tuple[date, int]]] = {}
    for name, account_id in account_ids.items():
        rows = await conn.execute(text(
            "SELECT reading_date, followers FROM account_snapshot WHERE account_id = :a AND reading_date >= :d "
            "AND followers IS NOT NULL ORDER BY reading_date"), {"a": account_id, "d": since})
        out[name] = [(r.reading_date, int(r.followers)) for r in rows]
    return out


# ---- The pulls (admin page) -------------------------------------------------------------


async def pull_status(conn: AsyncConnection) -> dict[str, Any]:
    complete = {r.name: r.updated_at for r in await conn.execute(text(
        "SELECT s.name, c.updated_at FROM pull_cursor c JOIN source s ON s.id = c.source_id WHERE c.stream = 'complete'"))}
    runs: dict[str, list[Any]] = {}
    for name in ("posting", "youtube", "curator"):
        runs[name] = (await conn.execute(text(
            "SELECT split_part(r.batch_key, ':', 1) step, r.status, r.started_at, r.finished_at, r.error "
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
        ("Curator posts with their story's context", "SELECT COUNT(*) FROM curator_post"),
        ("... of them on stories you rated", "SELECT COUNT(*) FROM curator_post WHERE rating_interest IS NOT NULL"),
        ("Comments (YouTube and the posting app's posts)", "SELECT COUNT(*) FROM content_comment"),
        ("... of them your own replies", "SELECT COUNT(*) FROM content_comment WHERE is_owner = 1"),
    )
    return [(label, int((await conn.execute(text(sql))).scalar() or 0)) for label, sql in queries]


async def video_shares(conn: AsyncConnection, video_id: str, tz) -> list[dict[str, Any]]:
    """The posting app's posts that linked to this YouTube video, one entry per local day they went
    out: {day, platforms, links}. Removed posts and dry runs are left out."""
    from ..insights.posts import to_local

    rows = (await conn.execute(text(
        "SELECT c.published_at, s.name platform, c.url FROM posting_video_link l "
        "JOIN content_item c ON c.id = l.content_item_id JOIN account a ON a.id = c.account_id "
        "JOIN source s ON s.id = a.source_id "
        "WHERE l.video_id = :v AND c.availability = 'public' AND c.external_id NOT LIKE 'dryrun-%' "
        "ORDER BY c.published_at NULLS FIRST, c.id"), {"v": video_id})).all()
    days: dict[date, dict[str, Any]] = {}
    for r in rows:
        day = to_local(r.published_at, tz).date()
        entry = days.setdefault(day, {"day": day, "platforms": [], "links": []})
        if r.platform not in entry["platforms"]:
            entry["platforms"].append(r.platform)
        if r.url:
            entry["links"].append((r.platform, r.url))
    return list(days.values())


def around(daily: dict[date, dict[str, float]], day: date, span: int = 3) -> tuple[int, int]:
    """A video's views in the ``span`` days before ``day``, and in ``day`` and the ``span`` - 1 after.
    A day Google left out counts as none."""
    def views(d: date) -> int:
        return int(sum(v for k, v in daily.get(d, {}).items() if k != "minutes"))

    before = sum(views(day - timedelta(days=i)) for i in range(1, span + 1))
    after = sum(views(day + timedelta(days=i)) for i in range(span))
    return before, after


# ---- Comments ---------------------------------------------------------------------

async def comment_rows(conn: AsyncConnection, since: datetime, until: datetime, where: str = "") -> list[dict[str, Any]]:
    """Comments written in [since, until), on the channel's videos and the posting app's posts,
    with what they were under. ``where`` is "youtube", a platform, or "" for all."""
    rows = await conn.execute(text(
        "SELECT m.content_item_id item_id, m.external_id, m.parent_external_id parent, "
        "  COALESCE(m.author_handle, m.author_name) author, m.body, m.published_at, m.likes, m.is_owner own, "
        "  c.external_id item_key, c.title, c.url, s.name source_name, "
        "  (SELECT t.body FROM content_text t WHERE t.content_item_id = c.id AND t.kind = 'sent' "
        "   ORDER BY t.fetched_at DESC, t.id DESC LIMIT 1) post_text "
        "FROM content_comment m JOIN content_item c ON c.id = m.content_item_id JOIN account a ON a.id = c.account_id "
        "JOIN source s ON s.id = a.source_id "
        "WHERE m.published_at >= :s AND m.published_at < :e" + (" AND s.name = :w" if where else "")
        + " ORDER BY m.published_at DESC, m.id DESC"), {"s": since, "e": until, "w": where})
    out = []
    for r in rows:
        youtube = r.source_name == "youtube"
        label = r.title if youtube else (r.post_text or "").strip().split("\n")[0][:90]
        out.append({
            "item_id": r.item_id, "external_id": r.external_id, "parent": r.parent, "author": r.author, "body": r.body,
            "published_at": r.published_at, "likes": r.likes, "own": bool(r.own), "where": r.source_name,
            "title": label or r.item_key, "url": r.url or (f"https://www.youtube.com/watch?v={r.item_key}" if youtube else None),
            # A video opens its page here; a post opens on its platform.
            "link": mount.url(f"/videos/{r.item_key}") if youtube else r.url,
        })
    return out


async def comment_sources(conn: AsyncConnection) -> list[str]:
    """Where comments have come from so far: "youtube" and platforms, in a fixed order."""
    names = {r[0] for r in await conn.execute(text(
        "SELECT DISTINCT s.name FROM content_comment m JOIN content_item c ON c.id = m.content_item_id "
        "JOIN account a ON a.id = c.account_id JOIN source s ON s.id = a.source_id"))}
    return (["youtube"] if "youtube" in names else []) + platform_order(names - {"youtube"})


async def video_comment_count(conn: AsyncConnection, item_id: int) -> int:
    """Comments from others under one video (all time)."""
    return int((await conn.execute(text(
        "SELECT COUNT(*) FROM content_comment WHERE content_item_id = :i AND is_owner = 0"), {"i": item_id})).scalar() or 0)


async def ab_tests(conn: AsyncConnection) -> list:
    """Every A/B test pulled from the posting app, with its versions, posts and verdict rows."""
    from ..insights import abtests as ab

    tests: dict[int, ab.Test] = {}
    for r in await conn.execute(text("SELECT * FROM ab_test ORDER BY created_at DESC NULLS LAST, id DESC")):
        tests[r.id] = ab.Test(r.id, r.name, r.change_kind, r.expectation, r.status, bool(r.excluded), r.excluded_reason,
                              r.source, r.verdict_note, r.created_at, r.closed_at)
    if not tests:
        return []
    for r in await conn.execute(text("SELECT * FROM ab_test_variant ORDER BY test_id, label")):
        if r.test_id in tests:
            tests[r.test_id].versions.append(ab.Version(r.label, r.description, r.waiting))
    # A post the posting pull has reached has an address to open; one it has not is still counted.
    links = {str(r.post_ref): r.url for r in await conn.execute(text(
        "SELECT c.post_ref, c.url FROM ab_test_member m JOIN content_item c ON c.post_ref = m.post_ref "
        "JOIN account a ON a.id = c.account_id WHERE a.external_id LIKE 'posting:%'"))}
    for r in await conn.execute(text("SELECT test_id, label, post_ref FROM ab_test_member ORDER BY test_id, label, post_ref")):
        version = tests[r.test_id].version(r.label) if r.test_id in tests else None
        if version is not None:
            version.posts.append(links.get(str(r.post_ref)) or "")
    results: dict[tuple[int, str], ab.Result] = {}
    for r in await conn.execute(text("SELECT * FROM ab_test_result ORDER BY test_id, platform")):
        if r.test_id in tests:
            result = ab.Result(r.platform, r.checkpoint, bool(r.per_follower), r.winner, r.margin_pct)
            results[(r.test_id, r.platform)] = result
            tests[r.test_id].results.append(result)
    for r in await conn.execute(text("SELECT * FROM ab_test_result_variant ORDER BY test_id, platform, label")):
        result = results.get((r.test_id, r.platform))
        if result is not None:
            result.scores.append(ab.Score(r.label, r.interactions, r.followers,
                                          float(r.per_1k) if r.per_1k is not None else None, r.views, r.comments))
    return list(tests.values())
