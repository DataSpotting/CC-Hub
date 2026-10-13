"""The Analytics page and the pages its cards open.

``/metrics`` is a single-page dashboard: the shell is rendered here, and
``static/js/metrics.js`` fills every widget from ``/api/metrics/dashboard``
with one set of filters. The detail pages (top posts, failures) are rendered
on the server -- they are lists to read, not widgets to play with.
"""

from __future__ import annotations

import csv
import io

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app import form_values
from app.database import get_db
from app.routes.calendar_view import TYPE_NAMES
from app.security import require_login
from app.templating import templates
from app.timeutils import utcnow
from services import digest_service, engagement_service, failure_report, metrics_service
from services.platforms import registry

router = APIRouter(tags=["metrics"])

#: Query parameters every filter-aware route reads.
_FILTER_KEYS = ("platform", "days", "start", "end", "kind", "author_field", "sentiment", "word", "weekday", "hour", "day", "post", "format", "topic", "emotion", "compare")


def _filters(request: Request) -> metrics_service.Filters:
    return metrics_service.parse_filters(**{k: request.query_params.get(k, "") for k in _FILTER_KEYS if k != "compare"},
                                         compare=request.query_params.get("compare", "1"))


def platform_names() -> dict[str, str]:
    return {key: cls.display_name for key, cls in registry.ADAPTERS.items()}


@router.get("/metrics", response_class=HTMLResponse)
async def metrics_page(request: Request, _user: str = Depends(require_login)):
    return templates.TemplateResponse(request, "metrics.html", {
        "periods": metrics_service.PERIODS,
        "metrics": metrics_service.METRICS,
        "platforms": [
            {"key": key, "name": cls.display_name}
            for key, cls in registry.ADAPTERS.items() if getattr(cls, "supports_metrics", False)
        ],
        "type_names": TYPE_NAMES,
    })


@router.get("/api/metrics/dashboard")
async def dashboard_data(request: Request, granularity: str = "day", metric: str = "interactions",
                         db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    data = await metrics_service.dashboard(
        db, _filters(request), granularity="week" if granularity == "week" else "day", metric=metric,
    )
    data["platform_names"] = platform_names()
    return JSONResponse(data)


@router.get("/api/metrics/posts")
async def posts_data(request: Request, sort: str = "score", db: AsyncSession = Depends(get_db),
                     _user: str = Depends(require_login)):
    rows = await metrics_service.posts(db, _filters(request), sort=sort if sort in ("newest", "interactions") else "score")
    return JSONResponse({"posts": rows, "platform_names": platform_names()})


@router.get("/api/metrics/posts.csv")
async def posts_csv(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    rows = await metrics_service.posts(db, _filters(request), sort="newest")
    out = io.StringIO()
    writer = csv.writer(out)
    columns = ("posted", "platform", "type", "format", "topic", "emotion", "text", "likes", "reposts", "replies", "quotes", "views", "saves", "reach", "score", "tone", "permalink")
    writer.writerow(columns)
    for row in rows:
        # A spreadsheet runs a cell that starts with = + - @ as a formula, and
        # quote text is pasted in from anywhere.
        writer.writerow([
            ("'" + str(v)) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else ("" if v is None else v)
            for v in (((row[c] or {}).get("label") if c in ("format", "emotion") else row[c]) for c in columns)
        ])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="posts.csv"'})


@router.get("/metrics/top", response_class=HTMLResponse)
async def top_page(request: Request, platform: str = "", days: str = "30", kind: str = "",
                   db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    filters = metrics_service.parse_filters(platform=platform, days=days, kind=kind)
    rows = await metrics_service.posts(db, filters, sort="score", limit=20)
    ranked = [r for r in rows if r["score"] is not None]
    growth = await metrics_service.growth_for(db, [r["id"] for r in ranked])
    return templates.TemplateResponse(request, "metrics_top.html", {
        "posts": ranked, "growth": growth, "days": filters.days, "platform": platform, "kind": kind,
        "periods": metrics_service.PERIODS, "platform_names": platform_names(), "type_names": TYPE_NAMES,
        "checkpoints": engagement_service.CHECKPOINTS,
    })


@router.get("/metrics/failures", response_class=HTMLResponse)
async def failures_page(request: Request, platform: str = "", days: str = "30",
                        db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    count = min(form_values.digits(days) or 30, metrics_service.MAX_DAYS)
    platform = platform if platform in registry.ADAPTERS else ""
    report = await failure_report.failures(db, days=count, platform=platform, now=utcnow())
    return templates.TemplateResponse(request, "metrics_failures.html", {
        "report": report, "days": count, "platform": platform,
        "periods": metrics_service.PERIODS, "platform_names": platform_names(),
    })


# --- The weekly digest -----------------------------------------------------------------------


def _week(raw: str):
    """A week's Monday from a path value: a bad date is a 404, a non-Monday is moved to its Monday."""
    day = form_values.day(raw)
    if day is None:
        raise HTTPException(status_code=404, detail="No such week")
    return day


@router.get("/metrics/digest", response_class=HTMLResponse)
async def digest_latest(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    latest = await digest_service.latest_summary(db)
    if latest is not None:
        return RedirectResponse(f"/metrics/digest/{latest['week_start'].isoformat()}", status_code=303)
    return templates.TemplateResponse(request, "metrics_digest.html", {
        "data": None, "week": None, "live": False, "past": [], "prev": None, "next": None,
        "last_week": digest_service.last_completed_week(), "platform_names": platform_names(),
    })


@router.get("/metrics/digest/{week}", response_class=HTMLResponse)
async def digest_page(request: Request, week: str, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    day = _week(week)
    monday = digest_service.monday_of(day)
    if monday != day:
        return RedirectResponse(f"/metrics/digest/{monday.isoformat()}", status_code=303)
    this_week = digest_service.current_week()
    if monday > this_week:
        raise HTTPException(status_code=404, detail="That week has not happened yet")
    live = monday == this_week
    # The week in progress is computed on the spot and never stored.
    data = await digest_service.build(db, monday) if live else await digest_service.get(db, monday)
    return templates.TemplateResponse(request, "metrics_digest.html", {
        "data": data, "week": monday, "live": live, "past": await digest_service.weeks(db),
        "prev": monday - digest_service.WEEK,
        "next": monday + digest_service.WEEK if monday < this_week else None,
        "last_week": digest_service.last_completed_week(), "platform_names": platform_names(),
    })


@router.post("/metrics/digest/{week}/regenerate")
async def digest_regenerate(week: str, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    monday = digest_service.monday_of(_week(week))
    if monday >= digest_service.current_week():
        # Only a finished week has a digest to rebuild; the current one is live.
        return RedirectResponse(f"/metrics/digest/{monday.isoformat()}", status_code=303)
    await digest_service.regenerate(db, monday)
    return RedirectResponse(f"/metrics/digest/{monday.isoformat()}", status_code=303)
