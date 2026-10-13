"""The weekly digest: one frozen summary of each Monday-to-Sunday week.

**Weeks are local.** ``week_start`` is the local Monday, and the window runs from
local midnight to local midnight seven calendar days later, converted through
``app/timeutils.py`` -- so a week with a clock change is 167 or 169 hours long
rather than quietly 168 and an hour off.

**A digest is a snapshot.** It is stored when written, so a past week keeps
reading as it did; "Regenerate" rebuilds it once its numbers have matured (a
post's numbers are read 1, 7, 15 and 30 days after it goes out, so a digest
written on Monday for a week that ended yesterday has young readings for the
last few days -- the page says how many posts are still maturing).

**Nothing polls.** ``ensure_latest`` rides the scheduler's daily refill like token
renewal does. It is idempotent and catches up: a droplet that was down over a
Monday makes the missing digest the next day, and the last ``CATCH_UP_WEEKS``
weeks are checked each time.

**Scores use the last ``HISTORY_DAYS``, not just the week.** A week of a handful
of posts has no meaningful "usual", so every post is scored against its
platform's usual over the preceding three months, and the week's posts are
picked out of that. Comparisons use the same footing as the Analytics page.

Everything in the stored ``data`` is JSON (dates as ISO strings), and every claim
in the text cites its numbers.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.models import PublishedPost, WeeklyDigest
from app.timeutils import local_day_start, to_local, utcnow
from services import metrics_service as ms
from services import post_insights

logger = logging.getLogger(__name__)

WEEK = timedelta(days=7)
#: Scores are judged against this much history, so a thin week still has a "usual".
HISTORY_DAYS = 90
#: The daily pass checks this many completed weeks for a missing digest.
CATCH_UP_WEEKS = 8
#: How many posts a section lists.
TOP_POSTS = 3
#: Fewest read posts a week needs before one is called the weakest.
WEAKEST_NEEDS = 5
#: A format must have this many read posts in the week to be named best.
FORMAT_NEEDS = 2
#: Suggestions at most.
MAX_TRY = 3

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


# --- Weeks --------------------------------------------------------------------------------


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def current_week(now: datetime | None = None) -> date:
    """The local Monday of the week ``now`` falls in."""
    return monday_of(to_local(now or utcnow()).date())


def last_completed_week(now: datetime | None = None) -> date:
    return current_week(now) - WEEK


def window(week_start: date) -> tuple[datetime, datetime]:
    """The week as naive UTC: local midnight Monday to local midnight the next Monday."""
    return local_day_start(week_start), local_day_start(week_start + WEEK)


def week_label(week_start: date) -> str:
    end = week_start + timedelta(days=6)
    first = week_start.strftime("%b %-d")
    last = end.strftime("%-d" if end.month == week_start.month else "%b %-d")
    return f"{first} \u2013 {last}, {end.year}"


def _hour(hour: int) -> str:
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


# --- Building ---------------------------------------------------------------------------------


async def build(session: AsyncSession, week_start: date, *, now: datetime | None = None) -> dict:
    """The digest for the week starting ``week_start`` (a local Monday), as JSON-ready data."""
    now = now or utcnow()
    week_start = monday_of(week_start)
    since, until = window(week_start)
    before = since - WEEK
    filters = ms.Filters()
    history = await ms.load_posts(session, filters, until - timedelta(days=HISTORY_DAYS), until)
    ms.score_posts(history)
    week_rows = [r for r in history if since <= r.posted_at < until]
    last_week = [r for r in history if before <= r.posted_at < since]
    table = post_insights.groups((r.features, r.score) for r in history if r.score is not None and r.features)

    current, previous = ms.totals(week_rows), ms.totals(last_week)
    changes = {k: ms.change(current[k], previous[k]) for k in ("posts", "views", "reach", "interactions", "engagement_rate")}
    failed, finished = await ms.failure_counts(session, filters, since, until)
    prior_failed, prior_finished = await ms.failure_counts(session, filters, before, since)
    followers = await ms.follower_series(session, filters, since - timedelta(days=1), until)
    follow_line = followers.get("all") or next(iter(followers.values()), [])
    in_week = [p for p in follow_line if p["date"] >= to_local(since).date().isoformat()]
    follower_change = in_week[-1]["followers"] - in_week[0]["followers"] if len(in_week) > 1 else None

    scored = sorted((r for r in week_rows if r.score is not None), key=lambda r: (-r.score, -r.id))
    top = [ms.post_dict(r, table) for r in scored[:TOP_POSTS] if r.score >= 1]
    weakest = ms.post_dict(scored[-1], table, reasons=False) if len(scored) >= WEAKEST_NEEDS and scored[-1].score < 1 else None

    formats = [f for f in ms.format_bars(week_rows) if f["score"] is not None and f["read"] >= FORMAT_NEEDS]
    best_format = formats[0] if formats else None
    feelings = [f for f in ms.emotion_bars(week_rows) if f["key"] != "neutral" and f["score"] is not None and f["read"] >= FORMAT_NEEDS]
    best_emotion = feelings[0] if feelings else None
    worst_format = formats[-1] if len(formats) > 1 else None
    times = ms.best_times(history)
    best_slot = times["top"][0] if times["top"] else None
    boards = ms.leaderboards(history, history)
    top_tag = boards["hashtags"]["ranked"][0] if boards["hashtags"]["ranked"] else None
    top_topic = boards["topics"]["ranked"][0] if boards["topics"]["ranked"] else None
    tags_used = {t for r in week_rows for t in r.tags}

    week_days = {(to_local(since).date() + timedelta(days=i)) for i in range(7)}
    posted_days = {r.local.date() for r in week_rows}
    empty_days = sorted(d.isoformat() for d in week_days - posted_days)

    first, last = to_local(since).date().isoformat(), (to_local(until - timedelta(seconds=1)).date()).isoformat()
    spikes = [s for s in ms.detect_spikes(ms.series(history).get("all", []), "interactions") if first <= s["date"] <= last]
    tones = [r.sentiment for r in week_rows]
    top_slots = {(c["weekday"], c["hour"]) for c in times["top"]}
    in_best = sum(1 for r in week_rows if (r.local.weekday(), r.local.hour) in top_slots)

    suggestions: list[str] = []
    if best_slot and week_rows and in_best < len(week_rows) / 2:
        suggestions.append(
            f"Post more at {WEEKDAYS[best_slot['weekday']]} {_hour(best_slot['hour'])}: it is your best slot "
            f"({best_slot['score']}\u00d7 usual over {best_slot['posts']} posts), and only {in_best} of this week's {len(week_rows)} posts went out in your top three."
        )
    if best_format and worst_format and worst_format["score"] > 0 and best_format["score"] >= 1.3 * worst_format["score"]:
        suggestions.append(
            f"Your {best_format['label']} outscored your {worst_format['label']} this week "
            f"(average score {best_format['score']} against {worst_format['score']}): lean toward the first."
        )
    if top_tag and top_tag["label"].lower() not in tags_used and (top_tag["lift"] or 0) >= post_insights.MIN_LIFT:
        suggestions.append(
            f"{top_tag['label']} is your best hashtag over the last {HISTORY_DAYS} days ({top_tag['lift']}\u00d7 average, {top_tag['posts']} posts) and was not used this week."
        )
    if len(empty_days) >= 2:
        suggestions.append(f"{len(empty_days)} of the 7 days had nothing posted; filling them is the easiest gain.")
    if failed:
        suggestions.append(f"{failed} post{'s' if failed != 1 else ''} failed this week; open the failures page and retry them.")

    return {
        "week_start": week_start.isoformat(),
        "label": week_label(week_start),
        "headline": _headline(current, changes, best_format),
        "totals": current, "previous": previous, "change": changes,
        "followers": {"change": follower_change, "now": in_week[-1]["followers"] if in_week else None},
        "failures": {"failed": failed, "finished": finished,
                     "rate": (failed / finished) if finished else None,
                     "rate_before": (prior_failed / prior_finished) if prior_finished else None},
        "top_posts": top, "weakest": weakest,
        "best_format": best_format, "formats": ms.format_bars(week_rows),
        "best_emotion": best_emotion, "emotions": ms.emotion_bars(week_rows),
        "best_slot": ({**best_slot, "label": f"{WEEKDAYS[best_slot['weekday']]} {_hour(best_slot['hour'])}"} if best_slot else None),
        "top_hashtag": top_tag, "top_topic": top_topic,
        "tone": round(sum(tones) / len(tones), 2) if tones else None,
        "spikes": spikes, "empty_days": empty_days,
        "suggestions": suggestions[:MAX_TRY],
        "maturing": sum(1 for r in week_rows if now - r.posted_at < WEEK),
        "unread": sum(1 for r in week_rows if not r.read),
        "history_days": HISTORY_DAYS,
        "built_at": now.isoformat(),
    }


def _headline(current: dict, changes: dict, best_format: dict | None) -> str:
    if not current["posts"]:
        return "No posts went out this week."
    bits = [f"{current['posts']} post{'s' if current['posts'] != 1 else ''}"]
    change = changes.get("interactions")
    if current["interactions"] is None:
        bits.append("no numbers read yet")
    elif change is None:
        bits.append(f"{current['interactions']} interactions")
    elif change == 0:
        bits.append("interactions flat on the week before")
    else:
        bits.append(f"interactions {'up' if change > 0 else 'down'} {abs(round(change * 100))}% on the week before")
    text = ", ".join(bits) + "."
    if best_format:
        text += f" {best_format['label']} did best."
    return text


# --- Storing -------------------------------------------------------------------------------------


async def store(session: AsyncSession, week_start: date, data: dict, *, now: datetime | None = None) -> None:
    """Write (or replace) a week's digest. A racing writer for the same week is harmless."""
    now = now or utcnow()
    row = (await session.execute(select(WeeklyDigest).where(WeeklyDigest.week_start == week_start))).scalar_one_or_none()
    if row is None:
        session.add(WeeklyDigest(week_start=week_start, created_at=now, data=data))
    else:
        row.data, row.created_at = data, now
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        row = (await session.execute(select(WeeklyDigest).where(WeeklyDigest.week_start == week_start))).scalar_one_or_none()
        if row is not None:
            row.data, row.created_at = data, now
            await session.commit()


async def get(session: AsyncSession, week_start: date) -> dict | None:
    row = (await session.execute(select(WeeklyDigest).where(WeeklyDigest.week_start == week_start))).scalar_one_or_none()
    return row.data if row is not None else None


async def regenerate(session: AsyncSession, week_start: date, *, now: datetime | None = None) -> dict:
    """Rebuild one completed week's digest and store it."""
    week_start = monday_of(week_start)
    data = await build(session, week_start, now=now)
    await store(session, week_start, data, now=now)
    return data


async def weeks(session: AsyncSession, *, limit: int = 26) -> list[dict]:
    """Stored digests, newest week first: just what a list needs."""
    rows = (await session.execute(select(WeeklyDigest).order_by(WeeklyDigest.week_start.desc()).limit(limit))).scalars().all()
    return [{"week_start": r.week_start, "label": r.data.get("label"), "headline": r.data.get("headline")} for r in rows]


async def latest_summary(session: AsyncSession) -> dict | None:
    found = await weeks(session, limit=1)
    return found[0] if found else None


async def ensure_latest(now: datetime | None = None) -> list[date]:
    """Write any missing digest for the last ``CATCH_UP_WEEKS`` completed weeks.

    Called from the daily refill. Idempotent: a week that has a digest is left
    alone (use ``regenerate`` to rebuild it). One week's failure is logged and
    never stops the others, nor the refill that called this. Returns the weeks
    it wrote.
    """
    now = now or utcnow()
    newest = last_completed_week(now)
    wanted = [newest - WEEK * i for i in range(CATCH_UP_WEEKS)]
    written: list[date] = []
    async with database.SessionLocal() as session:
        # Nothing to say about weeks before the first post: a fresh install
        # should not start with a shelf of "no posts went out" digests.
        earliest = (await session.execute(select(func.min(PublishedPost.posted_at)))).scalar_one_or_none()
        if earliest is None:
            return written
        wanted = [w for w in wanted if window(w)[1] > earliest]
        have = set((await session.execute(select(WeeklyDigest.week_start).where(WeeklyDigest.week_start.in_(wanted)))).scalars())
        for week_start in sorted(set(wanted) - have):
            try:
                await regenerate(session, week_start, now=now)
                written.append(week_start)
            except Exception:
                logger.exception("Could not write the digest for the week of %s", week_start)
                await session.rollback()
    if written:
        logger.info("Weekly digest written for %s", ", ".join(d.isoformat() for d in written))
    return written
