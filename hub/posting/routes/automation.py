"""The Automation page: configuring the recurring quote poster."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Author, ScheduledPost
from app.security import require_login
from app.templating import templates
from services import automation_service, quote_service
from services.platforms import registry
from services.posting_service import normalise_platforms
from services.scheduler_service import (
    describe_recurrence,
    preview_occurrences,
    scheduler_service,
)
from services.settings_service import (
    DEFAULT_COOLDOWN_DAYS,
    MAX_SLOTS,
    QuoteAutomation,
    get_quote_automation,
    normalise_slots,
    save_quote_automation,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["automation"])


def _collect_platforms(form) -> dict[str, dict]:
    """Read platform checkboxes and their per-platform options.

    Options arrive as ``opt__<platform>__<field>``, matching the Compose form.
    """
    result: dict[str, dict] = {}
    for platform in form.getlist("platforms"):
        options: dict[str, str] = {}
        prefix = f"opt__{platform}__"
        for key, value in form.multi_items():
            if key.startswith(prefix):
                text = (value or "").strip()
                if text:
                    options[key[len(prefix) :]] = text
        result[platform] = options
    return result


@router.get("/automation", response_class=HTMLResponse)
async def automation_page(
    request: Request,
    message: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    config = await get_quote_automation(db)
    head = await automation_service.find_managed_series(db)

    platform_cards = []
    for name, cls in registry.ADAPTERS.items():
        creds = await registry.load_credentials(db, name)
        platform_cards.append(
            {
                "key": name,
                "display_name": cls.display_name,
                "notes": cls.notes,
                "options": cls.post_option_fields,
                "configured": cls(creds).has_credentials(),
                "selected": name in config.platforms,
                "option_values": config.platforms.get(name, {}),
            }
        )

    authors = (await db.execute(select(Author).order_by(Author.name))).scalars().all()
    pool = await quote_service.pool_status(
        db, cooldown_days=config.cooldown_days, author_id=config.author_id
    )

    # Hand-made recurring posts, which the managed schedule must not touch.
    manual_series = [
        row
        for row in (
            (
                await db.execute(
                    select(ScheduledPost)
                    .where(
                        ScheduledPost.recurrence.is_not(None),
                        ScheduledPost.status == "pending",
                    )
                    .order_by(ScheduledPost.scheduled_time)
                )
            )
            .scalars()
            .all()
        )
        if not (row.options or {}).get(automation_service.AUTOMATION_FLAG)
    ]

    return templates.TemplateResponse(
        request,
        "automation.html",
        {
            "config": config,
            "head": head,
            "platforms": platform_cards,
            "authors": authors,
            "pool": pool,
            "manual_series": manual_series,
            "message": message,
            "error": error,
            "max_slots": MAX_SLOTS,
            "upcoming": preview_occurrences(config.recurrence, 6)
            if config.slots
            else [],
            "summary": describe_recurrence(config.recurrence) if config.slots else "",
            "platforms_of": normalise_platforms,
            "registered": scheduler_service.registered_post_ids(),
        },
    )


@router.post("/automation")
async def save_automation(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()

    slots = normalise_slots(form.getlist("slots"))

    try:
        cooldown_days = int(
            (form.get("cooldown_days") or str(DEFAULT_COOLDOWN_DAYS)).strip()
        )
    except ValueError:
        cooldown_days = DEFAULT_COOLDOWN_DAYS

    author_raw = (form.get("author_id") or "").strip()

    config = QuoteAutomation(
        enabled=form.get("enabled") == "on",
        slots=slots,
        cooldown_days=cooldown_days,
        content_type=form.get("content_type") or "quote_image",
        image_preset=form.get("image_preset") or "square",
        platforms=_collect_platforms(form),
        author_id=int(author_raw) if author_raw else None,
        max_retries=3,
    )

    problems = config.validate()
    if problems:
        # Save anyway when the schedule is off, so a half-finished setup is not
        # lost -- but never start a schedule that would fail on every run.
        if config.enabled:
            return RedirectResponse(
                f"/automation?error={' '.join(problems)}",
                status_code=status.HTTP_303_SEE_OTHER,
            )

    await save_quote_automation(db, config)
    head = await automation_service.apply(db, config)

    if config.enabled and head is not None:
        message = f"Quote schedule is on. Next post {head.scheduled_time:%b %d %H:%M} UTC."
    elif config.enabled:
        message = "Saved, but the schedule could not be started. Check the slots."
    else:
        message = "Saved. The quote schedule is off."

    if problems:
        message += " Still to fix: " + " ".join(problems)

    return RedirectResponse(
        f"/automation?message={message}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/api/automation/preview")
async def preview_automation(
    request: Request,
    count: int = Form(6),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Preview the schedule as currently filled in, without saving it.

    Read-only: nothing is stored, nothing is scheduled, and no quote's
    rotation state is touched.
    """
    form = await request.form()
    slots = normalise_slots(form.getlist("slots"))

    if not slots:
        return JSONResponse({"error": "Add at least one time slot."}, status_code=400)

    try:
        cooldown_days = int(
            (form.get("cooldown_days") or str(DEFAULT_COOLDOWN_DAYS)).strip()
        )
    except ValueError:
        cooldown_days = DEFAULT_COOLDOWN_DAYS

    author_raw = (form.get("author_id") or "").strip()
    author_id = int(author_raw) if author_raw else None

    config = QuoteAutomation(slots=slots, cooldown_days=cooldown_days)
    times = preview_occurrences(config.recurrence, max(1, min(count, 20)))

    chosen: list[int] = []
    rows = []
    for when in times:
        quote = await quote_service.select_quote(
            db,
            cooldown_days=cooldown_days,
            author_id=author_id,
            exclude_ids=set(chosen),
        )
        if quote is None:
            rows.append(
                {
                    "when": when.isoformat(),
                    "quote": None,
                    "author": None,
                    "note": "Pool exhausted — this run would be skipped.",
                }
            )
            continue

        chosen.append(quote.id)
        rows.append(
            {
                "when": when.isoformat(),
                "quote": quote.text[:110] + ("…" if len(quote.text) > 110 else ""),
                "author": quote.author.name if quote.author else None,
                "note": None,
            }
        )

    pool = await quote_service.pool_status(
        db, cooldown_days=cooldown_days, author_id=author_id
    )

    return JSONResponse(
        {
            "ok": True,
            "summary": describe_recurrence(config.recurrence),
            "rows": rows,
            "pool": {"available": pool.available_now, "total": pool.total_active},
            "runs_per_day": len(slots),
            "days_of_runway": (
                round(pool.available_now / len(slots), 1) if slots else 0
            ),
        }
    )
