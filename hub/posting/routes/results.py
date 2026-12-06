"""The Results page: every live post's numbers, and how each account matched.

Reads ``published_posts`` and their ``engagement_snapshots`` only; the
readings themselves are taken by ``services/engagement_service.py``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting import form_values
from hub.posting.database import get_db
from hub.posting.models import (
    EngagementSnapshot,
    PostTest,
    PublishedPost,
    QuoteSchedule,
    ScheduledPost,
)
from hub.posting.redirects import see_other
from hub.posting.routes.calendar_view import TYPE_NAMES
from hub.posting.security import require_login
from hub.posting.services import engagement_service, failure_report, history_service
from hub.posting.services.platforms import registry
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.templating import templates
from hub.posting.timeutils import utcnow

logger = logging.getLogger(__name__)
router = APIRouter(tags=["results"])

PAGE_SIZE = 50
PERIODS = {"7": 7, "30": 30, "90": 90, "all": None}
SORTS = {
    "newest": "Newest first",
    "interactions": "Most interactions",
    "likes": "Most likes",
    "views": "Most views",
}
METRICS = ("likes", "reposts", "replies", "quotes", "views", "saves")


@dataclass
class Row:
    post: PublishedPost
    latest: EngagementSnapshot | None
    history: list[EngagementSnapshot]
    schedule_name: str | None

    @property
    def text(self) -> str:
        return self.post.text_sent or self.post.quote_text or ""

    @property
    def checkpoints(self) -> set[int]:
        return {s.checkpoint for s in self.history}


def _when(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text) if text else None
    except ValueError:
        return None


def _latest_ids():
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
        .join(newest, (EngagementSnapshot.published_post_id == newest.c.pid) & (EngagementSnapshot.fetched_at == newest.c.at))
        .group_by(EngagementSnapshot.published_post_id)
        .subquery()
    )


def _filtered(columns, latest_ids, *, platform, origin, status, kind, schedule, days, now):
    """``columns`` from posts joined to their latest reading, as filtered."""
    query = (
        select(*columns)
        .select_from(PublishedPost)
        .outerjoin(
            EngagementSnapshot,
            (EngagementSnapshot.published_post_id == PublishedPost.id)
            & EngagementSnapshot.id.in_(select(latest_ids.c.sid)),
        )
        .outerjoin(ScheduledPost, ScheduledPost.id == PublishedPost.post_id)
        .outerjoin(QuoteSchedule, QuoteSchedule.id == ScheduledPost.schedule_id)
        .where(
            PublishedPost.external_id.is_not(None),
            PublishedPost.external_id.not_like(f"{engagement_service.DRY_RUN_PREFIX}%"),
        )
    )
    if platform in registry.ADAPTERS:
        query = query.where(PublishedPost.platform == platform)
    if origin in ("system", "manual"):
        query = query.where(PublishedPost.origin == origin)
    if status in ("live", "removed"):
        query = query.where(PublishedPost.status == status)
    if kind in TYPE_NAMES:
        query = query.where(PublishedPost.content_type == kind)
    if (schedule_id := form_values.digits(schedule)) is not None:
        query = query.where(ScheduledPost.schedule_id == schedule_id)
    if days is not None:
        query = query.where(PublishedPost.posted_at >= now - timedelta(days=days))
    return query


@router.get("/results", response_class=HTMLResponse)
async def results_page(
    request: Request,
    platform: str = "",
    origin: str = "",
    status: str = "live",
    kind: str = "",
    schedule: str = "",
    period: str = "30",
    sort: str = "newest",
    page: int = 0,
    message: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    now = utcnow()
    period = period if period in PERIODS else "30"
    sort = sort if sort in SORTS else "newest"
    latest_ids = _latest_ids()
    where = {
        "platform": platform, "origin": origin, "status": status, "kind": kind,
        "schedule": schedule, "days": PERIODS[period], "now": now,
    }

    interactions = (
        func.coalesce(EngagementSnapshot.likes, 0)
        + func.coalesce(EngagementSnapshot.reposts, 0)
        + func.coalesce(EngagementSnapshot.replies, 0)
        + func.coalesce(EngagementSnapshot.quotes, 0)
    )
    order = {
        "interactions": [interactions.desc()],
        "likes": [func.coalesce(EngagementSnapshot.likes, -1).desc()],
        "views": [func.coalesce(EngagementSnapshot.views, -1).desc()],
    }.get(sort, [])
    query = _filtered(
        (PublishedPost, EngagementSnapshot, QuoteSchedule.name), latest_ids, **where
    ).order_by(*order, PublishedPost.posted_at.desc(), PublishedPost.id.desc())

    page = max(0, page)
    found = (await db.execute(query.offset(page * PAGE_SIZE).limit(PAGE_SIZE))).all()

    ids = [post.id for post, _snap, _name in found]
    history: dict[int, list[EngagementSnapshot]] = {i: [] for i in ids}
    if ids:
        for snap in (
            await db.execute(
                select(EngagementSnapshot)
                .where(EngagementSnapshot.published_post_id.in_(ids))
                .order_by(EngagementSnapshot.fetched_at)
            )
        ).scalars():
            history[snap.published_post_id].append(snap)
    rows = [Row(post, snap, history[post.id], name) for post, snap, name in found]

    # Over everything the filters match, not just this page.
    totals = (
        await db.execute(
            _filtered(
                (
                    func.count(PublishedPost.id),
                    func.count(EngagementSnapshot.id),
                    *[func.sum(getattr(EngagementSnapshot, m)) for m in METRICS],
                ),
                latest_ids,
                **where,
            )
        )
    ).one()
    summary = {
        "posts": totals[0],
        "read": totals[1],
        **{m: (int(v) if v is not None else None) for m, v in zip(METRICS, totals[2:], strict=True)},
    }

    status_rows = []
    stored = await engagement_service.platform_status(db)
    for key, cls in registry.ADAPTERS.items():
        if not getattr(cls, "supports_metrics", False):
            continue
        entry = stored.get(key) or {}
        status_rows.append(
            {
                "key": key,
                "name": cls.display_name,
                "configured": cls(await registry.load_credentials(db, key)).has_credentials(),
                "checked_at": _when(entry.get("checked_at")),
                "matched_at": _when(entry.get("matched_at")),
                "error": entry.get("error"),
                # Shown with the warning: one from an older pass looked current.
                "error_at": _when(entry.get("error_at")),
                "missing": entry.get("missing"),
                "permission": cls.metrics_permission,
                "comments": getattr(cls, "supports_comments", False),
                "comments_error": entry.get("comments_error"),
                "comments_read_at": _when(entry.get("comments_read_at")),
                "comments_permission": getattr(cls, "comments_permission", None),
            }
        )

    history = await history_service.history_status(db)
    waiting = await history_service.pending(db, now)
    history_rows = [
        {"name": s["name"], "entry": history.get(s["key"]), "pending": waiting.get(s["key"], 0),
         "oldest": _when((history.get(s["key"]) or {}).get("oldest")),
         "loaded": _when((history.get(s["key"]) or {}).get("finished_at"))}
        for s in status_rows if s["configured"]
    ]

    schedules = list((await db.execute(select(QuoteSchedule).order_by(QuoteSchedule.id))).scalars())
    open_tests = list(
        (await db.execute(select(PostTest).where(PostTest.status == "open").order_by(PostTest.created_at.desc())))
        .scalars()
    )
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "rows": rows,
            "total": summary["posts"],
            "page": page,
            "more": (page + 1) * PAGE_SIZE < summary["posts"],
            "summary": summary,
            "status_rows": status_rows,
            "platform_names": {k: c.display_name for k, c in registry.ADAPTERS.items()},
            "type_names": TYPE_NAMES,
            "schedules": schedules,
            "periods": {"7": "Last 7 days", "30": "Last 30 days", "90": "Last 90 days", "all": "All time"},
            "sorts": SORTS,
            "filters": {
                "platform": platform, "origin": origin, "status": status, "kind": kind,
                "schedule": schedule, "period": period, "sort": sort,
            },
            "checkpoints": engagement_service.CHECKPOINTS,
            "history_rows": history_rows,
            "open_tests": open_tests,
            "message": message,
            "error": error,
        },
    )


#: How far back the failed posts page can look, in days.
FAILURE_PERIODS = (7, 30, 90)
MAX_FAILURE_DAYS = 365


@router.get("/results/failures", response_class=HTMLResponse)
async def failures_page(request: Request, platform: str = "", days: str = "30",
                        db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    """Failed and partly sent posts, to fix: a list with each platform's answer and Retry."""
    count = min(form_values.digits(days) or 30, MAX_FAILURE_DAYS)
    platform = platform if platform in registry.ADAPTERS else ""
    report = await failure_report.failures(db, days=count, platform=platform, now=utcnow())
    return templates.TemplateResponse(request, "results_failures.html", {
        "report": report, "days": count, "platform": platform, "periods": FAILURE_PERIODS,
        "platform_names": {k: c.display_name for k, c in registry.ADAPTERS.items()},
    })


@router.post("/results/history")
async def load_history(_user: str = Depends(require_login)):
    """List every account back to its first post and start reading the old ones, in the background."""
    from apscheduler.triggers.date import DateTrigger

    from hub.posting.timeutils import aware_utcnow

    scheduler_service.scheduler.add_job(
        history_service.load_in_background,
        DateTrigger(run_date=aware_utcnow()),
        id="history-load",
        replace_existing=True,
        misfire_grace_time=600,
    )
    return see_other(
        "/results",
        message="Loading every account's full history. Listing takes a few minutes; the old posts are then read "
        "300 a day until all are done. The Accounts section shows how far it has got.",
    )


@router.post("/results/refresh")
async def refresh_now(_user: str = Depends(require_login)):
    """Read every post from the last 30 days now, in the background."""
    from apscheduler.triggers.date import DateTrigger

    from hub.posting.timeutils import aware_utcnow

    scheduler_service.scheduler.add_job(
        engagement_service.refresh_in_background,
        DateTrigger(run_date=aware_utcnow()),
        id="engagement-refresh",
        replace_existing=True,
        misfire_grace_time=600,
    )
    return see_other(
        "/results",
        message="Reading every post from the last 30 days. Reload in a minute or two to see the numbers.",
    )


async def top_posts(db: AsyncSession, *, days: int = 7, limit: int = 3) -> list[Row]:
    """The posts from the last ``days`` with the most interactions so far."""
    latest_ids = _latest_ids()
    interactions = (
        func.coalesce(EngagementSnapshot.likes, 0)
        + func.coalesce(EngagementSnapshot.reposts, 0)
        + func.coalesce(EngagementSnapshot.replies, 0)
        + func.coalesce(EngagementSnapshot.quotes, 0)
    )
    query = (
        _filtered(
            (PublishedPost, EngagementSnapshot, QuoteSchedule.name), latest_ids,
            platform="", origin="", status="live", kind="", schedule="", days=days, now=utcnow(),
        )
        .where(EngagementSnapshot.id.is_not(None))
        .order_by(interactions.desc(), PublishedPost.posted_at.desc())
        .limit(limit)
    )
    return [Row(post, snap, [], name) for post, snap, name in (await db.execute(query)).all()]
