"""Posts that failed or only partly went out, and why, for the failures page.

``post_log`` has one row per platform per attempt; a post's story is the last
row on each platform. A platform that failed on attempt 1 and succeeded on
attempt 2 is not a failure any more, so the *latest* row decides.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import ScheduledPost
from app.timeutils import to_local, utcnow

FAILED_STATUSES = ("failed", "partial")


def _error_class(status: str, http_code: int | None) -> str:
    if status == "rate_limited":
        return "rate limited"
    if status == "invalid_content":
        return "platform refused the content"
    if http_code in (401, 403):
        return "sign-in or permission"
    if http_code and http_code >= 500:
        return "platform error"
    return "other"


async def failures(
    session: AsyncSession,
    *,
    days: int = 30,
    platform: str = "",
    now: datetime | None = None,
) -> dict:
    """Failed and partial posts in the last ``days``, newest first, plus counts."""
    now = now or utcnow()
    query = (
        select(ScheduledPost)
        .options(selectinload(ScheduledPost.logs))
        .where(
            ScheduledPost.status.in_(FAILED_STATUSES),
            ScheduledPost.scheduled_time >= now - timedelta(days=days),
        )
        .order_by(ScheduledPost.scheduled_time.desc(), ScheduledPost.id.desc())
    )
    posts_out = []
    by_day: Counter[str] = Counter()
    by_platform: Counter[str] = Counter()
    by_class: Counter[str] = Counter()
    for post in (await session.execute(query)).scalars():
        latest = {}
        for log in sorted(post.logs, key=lambda entry: (entry.attempt_number, entry.id)):
            latest[log.platform] = log
        bad = {name: log for name, log in latest.items() if log.status != "success"}
        if platform and platform not in bad:
            continue
        local = to_local(post.scheduled_time)
        text = (post.quote.text if post.quote is not None else None) or post.custom_text or post.custom_headline or ""
        errors = []
        for name, log in sorted(bad.items()):
            kind = _error_class(log.status, log.http_status_code)
            errors.append({
                "platform": name, "status": log.status, "kind": kind,
                "http": log.http_status_code, "message": log.error_message or "",
                "attempts": log.attempt_number,
            })
            by_platform[name] += 1
            by_class[kind] += 1
        by_day[local.date().isoformat()] += 1
        posts_out.append({
            "id": post.id, "status": post.status, "when": local.strftime("%b %d, %Y %-I:%M %p"),
            "type": post.content_type,
            "text": text, "error": post.error_message or "", "errors": errors,
            "succeeded": sorted(set(latest) - set(bad)), "retries": post.retry_count,
        })
    return {
        "posts": posts_out,
        "by_day": [{"date": d, "count": n} for d, n in sorted(by_day.items())],
        "by_platform": [{"platform": p, "count": n} for p, n in by_platform.most_common()],
        "by_kind": [{"kind": k, "count": n} for k, n in by_class.most_common()],
    }
