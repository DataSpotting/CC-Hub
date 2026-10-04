"""The month calendar of posts, with empty days flagged."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.database import get_db
from app.models import Quote, ScheduledPost
from app.security import require_login
from app.templating import templates
from app.timeutils import to_local, utcnow
from services import automation_service, calendar_service
from services.platforms import registry

router = APIRouter(tags=["calendar"])

TYPE_NAMES = {
    "custom_text": "Custom text",
    "quote": "Quote (text)",
    "quote_image": "Quote card",
    "image": "Image post",
    "custom_card": "Own-photo card",
    "news_link": "News link",
    "video": "Video",
}


async def active_posts(db: AsyncSession) -> list[ScheduledPost]:
    return list(
        (
            await db.execute(
                select(ScheduledPost)
                .options(joinedload(ScheduledPost.quote).joinedload(Quote.author))
                .where(ScheduledPost.status.in_(("pending", "processing")))
            )
        )
        .unique()
        .scalars()
        .all()
    )


async def finished_posts(db: AsyncSession, start, end) -> list[ScheduledPost]:
    """Finished posts whose send time, or planned time, falls in the window."""
    in_window = or_(
        ScheduledPost.posted_at.between(start, end),
        (ScheduledPost.posted_at.is_(None)) & ScheduledPost.scheduled_time.between(start, end),
    )
    return list(
        (
            await db.execute(
                select(ScheduledPost)
                .options(joinedload(ScheduledPost.quote).joinedload(Quote.author))
                .where(
                    ScheduledPost.status.in_(("posted", "partial", "failed", "skipped", "cancelled")),
                    in_window,
                )
            )
        )
        .unique()
        .scalars()
        .all()
    )


@router.get("/posts/calendar", response_class=HTMLResponse)
async def calendar_page(
    request: Request,
    month: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    now = utcnow()
    first = calendar_service.parse_month(month, to_local(now).date())
    # A week either side covers the days the grid shows from the next and
    # previous months.
    start = calendar_service.local_day_start(first - timedelta(days=7))
    end = calendar_service.local_day_start(first + timedelta(days=45))
    schedules = {s.id: s for s in await automation_service.list_schedules(db)}
    view = calendar_service.build_month(
        first, await active_posts(db), await finished_posts(db, start, end), now_utc=now,
        schedules=schedules,
    )
    platform_names = {k: cls.display_name for k, cls in registry.ADAPTERS.items()}
    return templates.TemplateResponse(
        request,
        "calendar.html",
        {
            "month": view,
            "type_names": TYPE_NAMES,
            "platform_names": platform_names,
            "by_type": calendar_service.summary_rows(view.planned_by_type, TYPE_NAMES),
            "by_platform": calendar_service.summary_rows(view.planned_by_platform, platform_names),
            "finished": calendar_service.summary_rows(view.finished_by_status),
            "today": to_local(now).date(),
            # A colour per schedule, in a fixed order so it does not change
            # between visits.
            "schedule_colour": {sid: i % 6 for i, sid in enumerate(sorted(schedules))},
        },
    )
