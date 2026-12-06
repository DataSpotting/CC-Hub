"""HTML pages: the dashboard."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from hub.posting.database import get_db
from hub.posting.models import PostLog, Quote, ScheduledPost
from hub.posting.routes import automation as automation_routes
from hub.posting.routes import results as results_routes
from hub.posting.routes.calendar_view import active_posts, finished_posts
from hub.posting.security import require_login
from hub.posting.services import (
    ab_tests,
    automation_service,
    calendar_service,
    posting_service,
    quote_service,
    settings_service,
    token_refresh,
)
from hub.posting.services.platforms import registry
from hub.posting.services.posting_service import normalise_platforms
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.templating import templates
from hub.posting.timeutils import to_local, utcnow

router = APIRouter(tags=["pages"])

#: Rows shown in "Recently finished" and "Delivery log" until asked for more.
RECENT_LIMIT = 5


@router.get("/api/scheduler/status")
async def scheduler_status(_user: str = Depends(require_login)):
    """What the scheduler currently holds.

    Exposed because an event-driven scheduler is invisible when idle: this is
    how you confirm a job was registered, moved, or removed.
    """
    heartbeat = scheduler_service.heartbeat
    jobs = []
    for job in scheduler_service.scheduler.get_jobs():
        # A job queued before the scheduler started has no next_run_time yet.
        run_time = getattr(job, "next_run_time", None)
        jobs.append(
            {"id": job.id, "next_run": run_time.isoformat() if run_time else None}
        )
    jobs.sort(key=lambda j: (j["next_run"] or ""))

    return {
        "running": heartbeat.running,
        "started_at": heartbeat.started_at.isoformat() if heartbeat.started_at else None,
        "last_wake": heartbeat.last_wake.isoformat() if heartbeat.last_wake else None,
        "last_wake_reason": heartbeat.last_wake_reason,
        "next_wake": heartbeat.next_wake.isoformat() if heartbeat.next_wake else None,
        "post_jobs": heartbeat.scheduled_jobs,
        "jobs": jobs,
    }


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    created: int | None = None,
    note: str | None = None,
    library: str | None = None,
    full: str = "",
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    now = utcnow()
    # "recent" / "logs" (comma separated) lift the cap on that table.
    expanded = {part for part in full.split(",") if part in ("recent", "logs")}
    day_ago = now - timedelta(hours=24)

    upcoming = (
        (
            await db.execute(
                select(ScheduledPost)
                .options(joinedload(ScheduledPost.quote).joinedload(Quote.author))
                .where(ScheduledPost.status.in_(("pending", "processing")))
                .order_by(ScheduledPost.scheduled_time)
                .limit(25)
            )
        )
        .unique()
        .scalars()
        .all()
    )

    finished = ScheduledPost.status.in_(
        ("posted", "partial", "failed", "skipped", "cancelled")
    )
    recent_query = (
        select(ScheduledPost)
        .options(joinedload(ScheduledPost.quote).joinedload(Quote.author))
        .where(finished)
        .order_by(ScheduledPost.id.desc())
    )
    logs_query = select(PostLog).order_by(PostLog.id.desc())
    if "recent" not in expanded:
        recent_query = recent_query.limit(RECENT_LIMIT)
    if "logs" not in expanded:
        logs_query = logs_query.limit(RECENT_LIMIT)

    recent = (await db.execute(recent_query)).unique().scalars().all()

    # How each thread among them went, per platform: a note, and whether
    # there is anything left for "Finish thread" to send.
    threads: dict[int, list[dict]] = {}
    if recent:
        rows = (
            await db.execute(
                select(PostLog)
                .where(PostLog.post_id.in_([p.id for p in recent]), PostLog.status == "success")
                .order_by(PostLog.id)
            )
        ).scalars().all()
        latest = {(row.post_id, row.platform): row for row in rows}
        for (post_id, platform), row in sorted(latest.items()):
            progress = posting_service.log_thread(row)
            if progress:
                threads.setdefault(post_id, []).append(
                    {
                        "platform": platform,
                        "note": posting_service.thread_note(progress),
                        "incomplete": posting_service.thread_incomplete(progress),
                    }
                )
    logs = (await db.execute(logs_query)).scalars().all()

    # Only counted when the table is capped: the button says how many more
    # there are, and a full view has no use for the number.
    recent_total = log_total = None
    if "recent" not in expanded:
        recent_total = (
            await db.execute(
                select(func.count()).select_from(ScheduledPost).where(finished)
            )
        ).scalar_one()
    if "logs" not in expanded:
        log_total = (
            await db.execute(select(func.count()).select_from(PostLog))
        ).scalar_one()

    pending_count = (
        await db.execute(
            select(func.count())
            .select_from(ScheduledPost)
            .where(ScheduledPost.status == "pending")
        )
    ).scalar_one()

    sent_24h = (
        await db.execute(
            select(func.count())
            .select_from(PostLog)
            .where(PostLog.status == "success", PostLog.posted_at >= day_ago)
        )
    ).scalar_one()

    failed_24h = (
        await db.execute(
            select(func.count())
            .select_from(PostLog)
            .where(PostLog.status != "success", PostLog.posted_at >= day_ago)
        )
    ).scalar_one()

    today_start = calendar_service.local_day_start(to_local(now).date())
    schedules = await automation_service.list_schedules(db)
    gap_days = calendar_service.upcoming_gaps(
        await active_posts(db),
        now_utc=now,
        finished=await finished_posts(db, today_start, now),
        schedules={s.id: s for s in schedules},
    )

    # Schedules that finished lately, and ones that are on but in trouble.
    names = await automation_routes.author_names(db)
    schedule_notes: list[dict] = []
    for schedule in schedules:
        if schedule.ended_at and not schedule.enabled and now - schedule.ended_at < timedelta(days=7):
            schedule_notes.append({"schedule": schedule, "kind": "info", "text": schedule.end_note or "Finished."})
        elif schedule.enabled:
            card = await automation_routes.schedule_card(db, schedule, names)
            for warning in card.warnings:
                schedule_notes.append({"schedule": schedule, "kind": "warn", "text": warning})

    best = await results_routes.top_posts(db)
    platform_labels = {k: c.display_name for k, c in registry.ADAPTERS.items()}
    test_results = [
        {"test": t, "lines": ab_tests.summary_lines(t.verdict, platform_labels)}
        for t in await ab_tests.recent_results(db, now)
    ]

    cooldown = await settings_service.default_cooldown_days(db)
    pool = await quote_service.pool_status(db, cooldown_days=cooldown)

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "upcoming": upcoming,
            "recent": recent,
            "logs": logs,
            "recent_total": recent_total,
            "log_total": log_total,
            "expanded": expanded,
            "recent_limit": RECENT_LIMIT,
            "pending_count": pending_count,
            "sent_24h": sent_24h,
            "failed_24h": failed_24h,
            "pool": pool,
            # Only the tokens that need attention: a warning nobody acts on
            # for weeks is how a 60-day token runs out.
            "token_warnings": {
                name: status
                for name, status in (await token_refresh.statuses(db)).items()
                if status["warn"]
            },
            "heartbeat": scheduler_service.heartbeat,
            "created": created,
            "library_note": library,
            "created_note": note,
            "schedule_notes": schedule_notes,
            "best": best,
            "test_results": test_results,
            "platform_names": {k: c.display_name for k, c in registry.ADAPTERS.items()},
            "gap_days": gap_days,
            "threads": threads,
            "gap_window": calendar_service.GAP_WINDOW_DAYS,
            "now": now,
            "platforms_of": normalise_platforms,
        },
    )
