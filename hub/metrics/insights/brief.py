"""The weekly brief: what went well in one Monday-to-Sunday week of posts, and what to try.

Rebuilt here from the posting app's weekly digest (the operator's choice: from scratch, no old
digests carried over). It is worked out when the page is opened, not stored: a week's numbers
settle once its posts' 30-day readings are in, so an old week reads the same each time, and the
page says how many posts are still too young to judge. Weeks are local (America/Chicago): local
midnight Monday to local midnight the next Monday, so a week with a clock change is 167 or 169
hours, not an hour off.

Scores are the same as on the Posts page (``posts.score_posts``: against the platform's 90 days
before each post, at the same checkpoint); the boards and slots read the last ``HISTORY_DAYS``.
Posting failures are not here: they are the posting app's to report, on its own Results page.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncConnection

from . import emotions, text
from . import posts as ps

WEEK = timedelta(days=7)
HISTORY_DAYS = 90
TOP_POSTS = 3
WEAKEST_NEEDS = 5
FORMAT_NEEDS = 2
MAX_TRY = 3
#: How many past weeks the list offers.
WEEKS_LISTED = 26
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def week_label(start: date) -> str:
    end = start + timedelta(days=6)
    last = f"{end.day}" if end.month == start.month else f"{end:%b} {end.day}"
    return f"{start:%b} {start.day} – {last}, {end.year}"


def hour_label(hour: int) -> str:
    return f"{hour % 12 or 12} {'am' if hour < 12 else 'pm'}"


def completed_weeks(now: datetime, tz: ZoneInfo, first_post: datetime | None) -> list[date]:
    """Completed weeks with posts possible in them, newest first."""
    if first_post is None:
        return []
    newest = monday_of(ps.to_local(now, tz).date()) - WEEK
    oldest = monday_of(ps.to_local(first_post, tz).date())
    out, week = [], newest
    while week >= oldest and len(out) < WEEKS_LISTED:
        out.append(week)
        week -= WEEK
    return out


def _headline(current: dict, changes: dict, best_format: dict | None) -> str:
    if not current["posts"]:
        return "No posts went out this week."
    bits = [f"{current['posts']} post{'s' if current['posts'] != 1 else ''}"]
    change = changes.get("interactions")
    if current["interactions"] is None:
        bits.append("no numbers read yet")
    elif change is None:
        bits.append(f"{current['interactions']:,} interactions")
    elif change == 0:
        bits.append("interactions flat on the week before")
    else:
        bits.append(f"interactions {'up' if change > 0 else 'down'} {abs(round(change * 100))}% on the week before")
    return ", ".join(bits) + "." + (f" {best_format['label']} did best." if best_format else "")


async def build(conn: AsyncConnection, week_start: date, tz: ZoneInfo, now: datetime, followers=None) -> dict:
    """One week's brief. ``followers``: per platform, [(day, count)] (from the dashboard's queries)."""
    week_start = monday_of(week_start)
    since, until = ps.local_day_start(week_start, tz), ps.local_day_start(week_start + WEEK, tz)
    before = ps.local_day_start(week_start - WEEK, tz)
    history = await ps.scored_posts(conn, until - timedelta(days=HISTORY_DAYS), until, tz)
    history = ps.merge_cross_posts(history)  # a post sent to five platforms is one post
    week = [r for r in history if since <= r.posted_at < until]
    last_week = [r for r in history if before <= r.posted_at < since]
    table = ps.reasons_table(history)

    current, previous = ps.totals(week), ps.totals(last_week)
    changes = {k: ps.change(current[k], previous[k]) for k in ("posts", "views", "reach", "interactions", "engagement_rate")}
    scored = sorted((r for r in week if r.score is not None), key=lambda r: (-r.score, -r.id))
    top = [(r, ps.reasons_for(r, table)) for r in scored[:TOP_POSTS] if r.score >= 1]
    weakest = scored[-1] if len(scored) >= WEAKEST_NEEDS and scored[-1].score < 1 else None
    formats = [f for f in ps.format_bars(week) if f["score"] is not None and f["read"] >= FORMAT_NEEDS]
    best_format, worst_format = (formats[0] if formats else None), (formats[-1] if len(formats) > 1 else None)
    feelings = [f for f in ps.emotion_bars(week) if f["key"] != emotions.NEUTRAL and f["score"] is not None and f["read"] >= FORMAT_NEEDS]
    # When to post comes from the same long, day-7 reading the Posts page uses, not from this week.
    timing, _, _ = await ps.load_timing(conn, until, tz, HISTORY_DAYS)
    times = ps.best_times(timing)
    best_slot = times["top"][0] if times["top"] else None
    boards = ps.leaderboards(history)
    top_tag = boards["hashtags"]["ranked"][0] if boards["hashtags"]["ranked"] else None
    top_topic = boards["topics"]["ranked"][0] if boards["topics"]["ranked"] else None
    tags_used = {t for r in week for t in r.tags}
    days = {week_start + timedelta(days=i) for i in range(7)}
    empty_days = sorted(days - {r.local.date() for r in week})
    spikes = [s for s in ps.detect_spikes(history, "interactions") if week_start <= s["date"] < week_start + WEEK]
    top_slots = {(c["weekday"], c["hour"]) for c in times["top"]}
    in_best = sum(1 for r in week if (r.local.weekday(), r.local.hour) in top_slots)

    follower_change = None
    if followers:
        change_sum, any_change = 0, False
        for points in followers.values():
            inside = [n for d, n in points if week_start - timedelta(days=1) <= d < week_start + WEEK]
            if len(inside) > 1:
                change_sum, any_change = change_sum + inside[-1] - inside[0], True
        follower_change = change_sum if any_change else None

    tries: list[str] = []
    if best_slot and week and in_best < len(week) / 2:
        tries.append(f"Post more on {WEEKDAYS[best_slot['weekday']]}s around {hour_label(best_slot['hour'])}: it is your best slot "
                     f"({best_slot['score']}× usual over {best_slot['posts']} posts), and only {in_best} of this week's "
                     f"{len(week)} posts went out in your top three slots.")
    if best_format and worst_format and worst_format["score"] > 0 and best_format["score"] >= 1.3 * worst_format["score"]:
        tries.append(f"Your {best_format['label']} posts outscored your {worst_format['label']} posts this week "
                     f"(average {best_format['score']}× usual against {worst_format['score']}×): lean toward the first.")
    if top_tag and top_tag["label"].lower() not in tags_used and (top_tag["lift"] or 0) >= text.MIN_LIFT:
        tries.append(f"{top_tag['label']} is your best hashtag over the last {HISTORY_DAYS} days ({top_tag['lift']}× average, "
                     f"{top_tag['posts']} posts) and was not used this week.")
    if len(empty_days) >= 2:
        tries.append(f"{len(empty_days)} of the 7 days had nothing posted; filling them is the easiest gain.")

    return {
        "week_start": week_start, "label": week_label(week_start), "headline": _headline(current, changes, best_format),
        "totals": current, "previous": previous, "change": changes, "follower_change": follower_change,
        "top": top, "weakest": weakest, "best_format": best_format, "formats": ps.format_bars(week),
        "best_emotion": feelings[0] if feelings else None,
        "best_slot": ({**best_slot, "label": f"{WEEKDAYS[best_slot['weekday']]} {hour_label(best_slot['hour'])}"} if best_slot else None),
        "top_tag": top_tag, "top_topic": top_topic, "emotions": [e for e in ps.emotion_bars(week) if e["posts"]],
        "tone": round(sum(r.sentiment for r in week) / len(week), 2) if week else None,
        "spikes": spikes, "empty_days": empty_days, "tries": tries[:MAX_TRY],
        "maturing": sum(1 for r in week if now - r.posted_at < timedelta(days=30)),
        "unread": sum(1 for r in week if not r.read), "history_days": HISTORY_DAYS,
    }
