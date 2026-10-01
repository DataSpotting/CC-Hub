"""The Automation page: configuring the recurring quote poster."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import card_form
from app.database import get_db
from app.models import Author, ScheduledPost
from app.redirects import see_other
from app.security import require_login
from app.templating import templates
from app.timeutils import to_local, utcnow
from services import automation_service, quote_service
from services.platforms import registry
from services.posting_service import normalise_platforms
from services.recurrence import (
    WEEKDAY_CODES,
    WEEKDAY_NAMES,
    describe_recurrence,
    occurrences_per_month,
    preview_occurrences,
)
from services.scheduler_service import scheduler_service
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

#: (code, full name) pairs for the weekday controls.
WEEKDAYS = list(zip(WEEKDAY_CODES, WEEKDAY_NAMES, strict=True))

FREQUENCY_CHOICES = [
    ("daily", "Every day"),
    ("interval", "Every so many days"),
    ("weekly", "On chosen days of the week"),
    ("monthly", "On chosen days of the month"),
    ("nth", "On the nth weekday of the month"),
    ("quarterly", "Once a quarter"),
]

NTH_CHOICES = [
    ("1", "first"),
    ("2", "second"),
    ("3", "third"),
    ("4", "fourth"),
    ("5", "fifth"),
    ("last", "last"),
]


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


def _config_from_form(form) -> QuoteAutomation:
    """Build a configuration from the Automation form.

    Shared by saving and previewing so that what the preview shows is exactly
    what saving would schedule.
    """

    def number(name: str, fallback: int) -> int:
        try:
            return int((form.get(name) or "").strip())
        except ValueError:
            return fallback

    def optional_int(name: str) -> int | None:
        """Blank or unparseable both mean "no filter", as an empty select does."""
        text = (form.get(name) or "").strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            logger.warning("Ignoring unparseable %s %r", name, text)
            return None

    return QuoteAutomation(
        enabled=form.get("enabled") == "on",
        slots=normalise_slots(form.getlist("slots")),
        cooldown_days=number("cooldown_days", DEFAULT_COOLDOWN_DAYS),
        content_type=form.get("content_type") or "quote_image",
        image_preset=form.get("image_preset") or "square",
        card_style=card_form.raw_style_from_form(form),
        platforms=_collect_platforms(form),
        author_id=optional_int("author_id"),
        max_retries=3,
        frequency=form.get("frequency") or "daily",
        interval_days=number("interval_days", 3),
        start_date=(form.get("start_date") or "").strip() or None,
        weekdays=form.getlist("weekdays"),
        month_days=form.getlist("month_days"),
        nth=form.get("nth") or "3",
        nth_weekday=form.get("nth_weekday") or "mon",
        quarter_day=form.get("quarter_day") or "first",
    )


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
        db,
        cooldown_days=config.cooldown_days,
        author_id=config.author_id,
        max_chars=registry.tightest_text_limit(config.platforms),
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
            "upcoming": preview_occurrences(config.recurrence, 6),
            "summary": describe_recurrence(config.recurrence)
            if config.recurrence
            else "",
            "platforms_of": normalise_platforms,
            "registered": scheduler_service.registered_post_ids(),
            "weekdays": WEEKDAYS,
            "frequencies": FREQUENCY_CHOICES,
            "nth_choices": NTH_CHOICES,
            "month_day_numbers": range(1, 32),
            "today": to_local(utcnow()).date().isoformat(),
        },
    )


@router.post("/automation")
async def save_automation(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    config = _config_from_form(form)

    # Pin the phase of an "every N days" schedule the first time it is saved.
    # Left unset, the anchor would default to whatever today happens to be, so
    # every later save would silently shift which days the series lands on.
    if config.frequency == "interval" and not config.start_date:
        config.start_date = config.anchor_date.isoformat()

    problems = config.validate()
    if problems:
        # Save anyway when the schedule is off, so a half-finished setup is not
        # lost -- but never start a schedule that would fail on every run.
        if config.enabled:
            return see_other("/automation", error=" ".join(problems))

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

    return see_other("/automation", message=message)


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
    config = _config_from_form(form)

    if not config.slots:
        return JSONResponse({"error": "Add at least one time slot."}, status_code=400)

    if not config.recurrence:
        problems = config.validate()
        return JSONResponse(
            {"error": problems[0] if problems else "That schedule is not usable."},
            status_code=400,
        )

    cooldown_days = config.cooldown_days
    author_id = config.author_id
    # The preview must apply the same length filter posting will, or it shows
    # quotes that would never actually be chosen.
    max_chars = registry.tightest_text_limit(config.platforms)
    times = preview_occurrences(config.recurrence, max(1, min(count, 20)))

    chosen: list[int] = []
    rows = []
    for when in times:
        quote = await quote_service.select_quote(
            db,
            cooldown_days=cooldown_days,
            author_id=author_id,
            exclude_ids=set(chosen),
            max_chars=max_chars,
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
        db, cooldown_days=cooldown_days, author_id=author_id, max_chars=max_chars
    )
    per_month = occurrences_per_month(config.recurrence)

    return JSONResponse(
        {
            "ok": True,
            "summary": describe_recurrence(config.recurrence),
            "rows": rows,
            "pool": {"available": pool.available_now, "total": pool.total_active},
            "posts_per_month": round(per_month, 1),
            # How long the pool lasts at this rate. None when the schedule
            # posts so rarely that the number would be meaningless.
            "days_of_runway": (
                round(pool.available_now * 30 / per_month) if per_month else None
            ),
        }
    )
