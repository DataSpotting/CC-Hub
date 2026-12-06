"""The Automation page: quote schedules, each posting from the rotation.

``/automation`` lists them; ``/automation/new`` and ``/automation/<id>`` are the
form for one. A schedule's own series and its end are kept by
``services/automation_service.py``; two schedules sharing a platform are kept
apart by ``services/schedule_clash.py``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting import card_form, form_values
from hub.posting.database import get_db
from hub.posting.models import AUTHOR_FIELDS, Author, Quote, QuoteSchedule, ScheduledPost
from hub.posting.redirects import see_other
from hub.posting.security import require_login
from hub.posting.services import automation_service, quote_service, schedule_clash
from hub.posting.services.platforms import registry
from hub.posting.services.posting_service import normalise_platforms
from hub.posting.services.quote_service import QuotePool
from hub.posting.services.recurrence import (
    WEEKDAY_CODES,
    WEEKDAY_NAMES,
    describe_recurrence,
    occurrences_per_month,
)
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.services.settings_service import (
    DEFAULT_COOLDOWN_DAYS,
    MAX_END_POSTS,
    MAX_END_WEEKS,
    MAX_SLOTS,
    QuoteAutomation,
    normalise_slots,
)
from hub.posting.templating import templates
from hub.posting.timeutils import format_local, to_local, utcnow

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

END_CHOICES = [
    ("never", "Keep going until I turn it off"),
    ("date", "Until a date"),
    ("weeks", "For a number of weeks"),
    ("posts", "For a number of posts"),
]

#: Fewer days of quotes than this left at the current pace is worth a warning.
RUNWAY_WARN_DAYS = 30
#: Runs listed under "Coming up", across every schedule.
COMING_UP = 12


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
    """Build a configuration from the schedule form.

    Shared by saving and previewing so that what the preview shows is exactly
    what saving would schedule.
    """

    def number(name: str, fallback: int) -> int:
        # Bounded: validate() refuses the out-of-range ones, but a schedule
        # that is off may be saved as typed, and its page still works out a
        # cooldown date from it.
        value = form_values.digits(form.get(name))
        return fallback if value is None else min(value, 100_000)

    def text(name: str) -> str | None:
        return (form.get(name) or "").strip() or None

    return QuoteAutomation(
        enabled=form.get("enabled") == "on",
        slots=normalise_slots(form.getlist("slots")),
        cooldown_days=number("cooldown_days", DEFAULT_COOLDOWN_DAYS),
        content_type=form.get("content_type") or "quote_image",
        image_preset=form.get("image_preset") or "square",
        card_style=card_form.raw_style_from_form(form),
        platforms=_collect_platforms(form),
        author_ids=sorted(
            {n for a in form.getlist("author_ids") if (n := form_values.digits(a)) is not None}
        ),
        author_fields=sorted({str(f) for f in form.getlist("author_fields") if f}),
        rotation=form.get("rotation") or "authors",
        max_retries=3,
        frequency=form.get("frequency") or "daily",
        interval_days=number("interval_days", 3),
        start_date=text("start_date"),
        weekdays=form.getlist("weekdays"),
        month_days=form.getlist("month_days"),
        nth=form.get("nth") or "3",
        nth_weekday=form.get("nth_weekday") or "mon",
        quarter_day=form.get("quarter_day") or "first",
        starts_on=text("starts_on"),
        end_kind=form.get("end_kind") or "never",
        end_date=text("end_date"),
        end_weeks=number("end_weeks", 4),
        end_posts=number("end_posts", 30),
    )


def _pool(config: QuoteAutomation) -> QuotePool:
    return QuotePool(author_ids=tuple(config.author_ids), author_fields=tuple(config.author_fields))


async def _unknown_authors(db: AsyncSession, config: QuoteAutomation) -> list[str]:
    if not config.author_ids:
        return []
    found = set(
        (await db.execute(select(Author.id).where(Author.id.in_(config.author_ids)))).scalars()
    )
    missing = [a for a in config.author_ids if a not in found]
    return ["One of the chosen authors no longer exists; untick it."] if missing else []


async def _problems(
    db: AsyncSession, config: QuoteAutomation, schedule: QuoteSchedule
) -> list[str]:
    """Everything that stops this configuration being saved as it stands.

    A schedule that is off may be saved half-finished (except for authors that
    do not exist); one being turned on must be sound, and must not clash.
    """
    problems = config.validate()
    problems += await _unknown_authors(db, config)
    if config.enabled and not problems:
        others = await automation_service.list_schedules(db)
        clash = schedule_clash.find_clash(_trial(schedule, config), config, others)
        if clash is not None:
            problems.append(clash.message())
    return problems


def _trial(schedule: QuoteSchedule | None, config: QuoteAutomation) -> QuoteSchedule:
    """The schedule as it would be once saved, for working out its runs.

    Turning it on starts its clock now, as saving will.
    """
    starting = schedule is None or not schedule.enabled
    return QuoteSchedule(
        id=schedule.id if schedule is not None else None,
        name=schedule.name if schedule is not None else "",
        enabled=config.enabled,
        config={},
        posts_sent=0 if starting else schedule.posts_sent,
        started_at=utcnow() if starting else schedule.started_at,
    )


# --- What the pages show about a schedule ------------------------------------


@dataclass
class Card:
    schedule: QuoteSchedule
    config: QuoteAutomation
    head: ScheduledPost | None
    summary: str
    window: str
    who: str
    platforms: list[str]
    pool: quote_service.PoolStatus
    runway_days: int | None
    last: ScheduledPost | None
    warnings: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        if self.schedule.enabled:
            if self.head is None:
                return "stalled"
            starts = self.config.starts_on_date
            return "waiting" if starts and starts > to_local(utcnow()).date() else "on"
        return "finished" if self.schedule.ended_at else "off"


def _who(config: QuoteAutomation, names: dict[int, str]) -> str:
    parts = [names.get(a, f"#{a}") for a in config.author_ids]
    parts += [f"anyone in {f}" for f in config.author_fields]
    if not parts:
        return "Every author"
    if len(parts) > 4:
        return ", ".join(parts[:4]) + f" and {len(parts) - 4} more"
    return ", ".join(parts)


async def schedule_card(db: AsyncSession, schedule: QuoteSchedule, names: dict[int, str]) -> Card:
    config = automation_service.config_of(schedule)
    head = await automation_service.find_managed_series(db, schedule.id)
    pool = await quote_service.pool_status(
        db,
        cooldown_days=config.cooldown_days,
        pool=_pool(config),
        **registry.text_caps(config.platforms),
    )
    per_month = occurrences_per_month(config.recurrence) if config.recurrence else 0
    runway = round(pool.available_now * 30 / per_month) if per_month else None
    last = (
        await db.execute(
            select(ScheduledPost)
            .where(ScheduledPost.schedule_id == schedule.id, ScheduledPost.status != "pending")
            .order_by(func.coalesce(ScheduledPost.posted_at, ScheduledPost.scheduled_time).desc())
            .limit(1)
        )
    ).scalars().first()

    card = Card(
        schedule=schedule,
        config=config,
        head=head,
        summary=describe_recurrence(config.recurrence) if config.recurrence else "No usable times yet",
        window=automation_service.describe_window(schedule, config),
        who=_who(config, names),
        platforms=[
            registry.ADAPTERS[p].display_name if p in registry.ADAPTERS else p
            for p in config.platforms
        ],
        pool=pool,
        runway_days=runway,
        last=last,
    )
    if schedule.enabled:
        if pool.total_active == 0:
            card.warnings.append("No active quote matches its authors and platforms, so every run would be skipped.")
        elif pool.exhausted:
            until = f" until {format_local(pool.next_available_at)}" if pool.next_available_at else ""
            card.warnings.append(f"Out of quotes: every match was posted inside the cooldown, so runs are skipped{until}.")
        elif runway is not None and runway < RUNWAY_WARN_DAYS:
            card.warnings.append(
                f"Runs out of quotes in about {runway} days at this pace ({pool.available_now} left). "
                "Add quotes or authors, post less often, or shorten the cooldown."
            )
        if head is None:
            card.warnings.append("It is on but nothing is scheduled. Save it again to restart it.")
    return card


async def author_names(db: AsyncSession) -> dict[int, str]:
    return dict((await db.execute(select(Author.id, Author.name))).all())


def coming_up(cards: list[Card], count: int = COMING_UP) -> list[dict]:
    """The next runs across every schedule that is on, soonest first."""
    rows: list[dict] = []
    for card in cards:
        if card.head is None or not card.schedule.enabled:
            continue
        when: datetime | None = card.head.scheduled_time
        for _ in range(count):
            if when is None:
                break
            rows.append({"when": when, "card": card})
            when = automation_service.next_run(card.schedule, card.config, after=when)
    rows.sort(key=lambda r: r["when"])
    return rows[:count]


# --- The list -----------------------------------------------------------------


@router.get("/automation", response_class=HTMLResponse)
async def automation_page(
    request: Request,
    message: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    names = await author_names(db)
    cards = [await schedule_card(db, s, names) for s in await automation_service.list_schedules(db)]

    # Hand-made recurring posts, which the schedules never touch.
    manual_series = list(
        (
            await db.execute(
                select(ScheduledPost)
                .where(
                    ScheduledPost.recurrence.is_not(None),
                    ScheduledPost.status == "pending",
                    ScheduledPost.schedule_id.is_(None),
                )
                .order_by(ScheduledPost.scheduled_time)
            )
        ).scalars()
    )
    manual_series = [
        row for row in manual_series
        if not (row.options or {}).get(automation_service.AUTOMATION_FLAG)
    ]

    return templates.TemplateResponse(
        request,
        "automation.html",
        {
            "cards": cards,
            "coming": coming_up(cards),
            "manual_series": manual_series,
            "message": message,
            "error": error,
            "platforms_of": normalise_platforms,
            "registered": scheduler_service.registered_post_ids(),
            "max_schedules": automation_service.MAX_SCHEDULES,
            "min_gap": schedule_clash.MIN_GAP_MINUTES,
        },
    )


# --- One schedule: the form ---------------------------------------------------


async def _form_context(
    db: AsyncSession,
    *,
    schedule: QuoteSchedule | None,
    config: QuoteAutomation,
    name: str,
    error: str | None = None,
    message: str | None = None,
) -> dict:
    platform_cards = []
    for key, cls in registry.ADAPTERS.items():
        creds = await registry.load_credentials(db, key)
        platform_cards.append(
            {
                "key": key,
                "display_name": cls.display_name,
                "notes": cls.notes,
                "options": cls.post_option_fields,
                "configured": cls(creds).has_credentials(),
                "selected": key in config.platforms,
                "option_values": config.platforms.get(key, {}),
            }
        )

    authors = list((await db.execute(select(Author).order_by(Author.name))).scalars())
    counts = dict(
        (
            await db.execute(
                select(Quote.author_id, func.count())
                .where(Quote.status == "active")
                .group_by(Quote.author_id)
            )
        ).all()
    )
    field_counts: dict[str, int] = {}
    for author in authors:
        if author.field:
            field_counts[author.field] = field_counts.get(author.field, 0) + 1

    card = None
    history: list[ScheduledPost] = []
    if schedule is not None and schedule.id is not None:
        card = await schedule_card(db, schedule, {a.id: a.name for a in authors})
        history = list(
            (
                await db.execute(
                    select(ScheduledPost)
                    .where(ScheduledPost.schedule_id == schedule.id, ScheduledPost.status != "pending")
                    .order_by(func.coalesce(ScheduledPost.posted_at, ScheduledPost.scheduled_time).desc())
                    .limit(10)
                )
            ).scalars()
        )

    return {
        "schedule": schedule,
        "card": card,
        "history": history,
        "name": name,
        "config": config,
        "platforms": platform_cards,
        "authors": authors,
        "author_quote_counts": counts,
        "fields": AUTHOR_FIELDS,
        "field_counts": field_counts,
        "message": message,
        "error": error,
        "max_slots": MAX_SLOTS,
        "weekdays": WEEKDAYS,
        "frequencies": FREQUENCY_CHOICES,
        "nth_choices": NTH_CHOICES,
        "end_choices": END_CHOICES,
        "max_end_weeks": MAX_END_WEEKS,
        "max_end_posts": MAX_END_POSTS,
        "month_day_numbers": range(1, 32),
        "today": to_local(utcnow()).date().isoformat(),
        "min_gap": schedule_clash.MIN_GAP_MINUTES,
    }


async def _load(db: AsyncSession, schedule_id: int) -> QuoteSchedule | None:
    return await db.get(QuoteSchedule, schedule_id)


@router.get("/automation/new", response_class=HTMLResponse)
async def new_schedule_page(
    request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    config = QuoteAutomation()
    if (await db.execute(select(func.count(QuoteSchedule.id)))).scalar_one() == 0:
        name = "Quote schedule"
    else:
        name = ""
    return templates.TemplateResponse(
        request, "automation_edit.html", await _form_context(db, schedule=None, config=config, name=name)
    )


@router.get("/automation/{schedule_id}", response_class=HTMLResponse)
async def schedule_page(
    schedule_id: int,
    request: Request,
    message: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    schedule = await _load(db, schedule_id)
    if schedule is None:
        return see_other("/automation", error="That schedule no longer exists.")
    return templates.TemplateResponse(
        request,
        "automation_edit.html",
        await _form_context(
            db, schedule=schedule, config=automation_service.config_of(schedule),
            name=schedule.name, message=message, error=error,
        ),
    )


async def _save(request: Request, db: AsyncSession, schedule: QuoteSchedule | None):
    form = await request.form()
    config = _config_from_form(form)
    name = automation_service.clean_name(form.get("name"))

    # Pin the phase of an "every N days" schedule the first time it is saved.
    # Left unset, the anchor would default to whatever today happens to be, so
    # every later save would silently shift which days the series lands on.
    if config.frequency == "interval" and not config.start_date:
        config.start_date = (config.starts_on_date or config.anchor_date).isoformat()

    if schedule is None:
        count = (await db.execute(select(func.count(QuoteSchedule.id)))).scalar_one()
        if count >= automation_service.MAX_SCHEDULES:
            return see_other("/automation", error=f"There are already {count} schedules; delete one first.")

    problems = await _problems(db, config, schedule or _trial(None, config))
    # A schedule that is off may be saved half-finished, so a setup is not
    # lost -- but never one turned on that would fail on every run or clash,
    # nor one naming authors that are gone.
    blocking = problems if config.enabled else await _unknown_authors(db, config)
    if blocking:
        page = templates.TemplateResponse(
            request,
            "automation_edit.html",
            await _form_context(db, schedule=schedule, config=config, name=name, error=" ".join(blocking)),
            status_code=400,
        )
        return page

    schedule = await automation_service.save(db, config, schedule=schedule, name=name)
    head = await automation_service.apply(db, schedule)

    if config.enabled and head is not None:
        message = f"“{schedule.name}” is on. Next post {format_local(head.scheduled_time)}."
    elif config.enabled:
        message = schedule.end_note or "Saved, but it has nothing to run. Check its times and dates."
    else:
        message = f"Saved. “{schedule.name}” is off."
    if problems and not config.enabled:
        message += " Still to fix before it can be turned on: " + " ".join(problems)
    return see_other(f"/automation/{schedule.id}", message=message)


@router.post("/automation/new")
async def create_schedule(request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)):
    return await _save(request, db, None)


@router.post("/automation/{schedule_id}")
async def save_schedule(
    schedule_id: int, request: Request, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    schedule = await _load(db, schedule_id)
    if schedule is None:
        return see_other("/automation", error="That schedule no longer exists.")
    return await _save(request, db, schedule)


# --- One schedule: the buttons -------------------------------------------------


@router.post("/automation/{schedule_id}/toggle")
async def toggle_schedule(
    schedule_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    schedule = await _load(db, schedule_id)
    if schedule is None:
        return see_other("/automation", error="That schedule no longer exists.")
    if schedule.enabled:
        await automation_service.turn_off(db, schedule)
        return see_other("/automation", message=f"“{schedule.name}” is off.")

    config = automation_service.config_of(schedule)
    config.enabled = True
    problems = await _problems(db, config, schedule)
    if problems:
        return see_other("/automation", error=f"“{schedule.name}” was not turned on. " + " ".join(problems))
    schedule = await automation_service.save(db, config, schedule=schedule)
    head = await automation_service.apply(db, schedule)
    if head is None:
        return see_other("/automation", error=schedule.end_note or f"“{schedule.name}” has nothing to run.")
    return see_other("/automation", message=f"“{schedule.name}” is on. Next post {format_local(head.scheduled_time)}.")


@router.post("/automation/{schedule_id}/duplicate")
async def duplicate_schedule(
    schedule_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    schedule = await _load(db, schedule_id)
    if schedule is None:
        return see_other("/automation", error="That schedule no longer exists.")
    count = (await db.execute(select(func.count(QuoteSchedule.id)))).scalar_one()
    if count >= automation_service.MAX_SCHEDULES:
        return see_other("/automation", error=f"There are already {count} schedules; delete one first.")
    copy = await automation_service.duplicate(db, schedule)
    return see_other(
        f"/automation/{copy.id}",
        message="A copy, turned off. Change its times or platforms so it does not clash, then turn it on.",
    )


@router.post("/automation/{schedule_id}/delete")
async def delete_schedule(
    schedule_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    schedule = await _load(db, schedule_id)
    if schedule is None:
        return see_other("/automation", error="That schedule no longer exists.")
    name = schedule.name
    await automation_service.delete(db, schedule)
    return see_other("/automation", message=f"“{name}” deleted. Posts it already sent are kept.")


@router.post("/automation/{schedule_id}/post-now")
async def post_one_now(
    schedule_id: int, db: AsyncSession = Depends(get_db), _user: str = Depends(require_login)
):
    """Send one post from the schedule straight away, to see what it makes.

    A one-off post with the schedule's settings: it counts as a real post (the
    quote is marked used) but not towards the schedule's "after N posts", and
    the series' next run is left where it is.
    """
    schedule = await _load(db, schedule_id)
    if schedule is None:
        return see_other("/automation", error="That schedule no longer exists.")
    config = automation_service.config_of(schedule)
    problems = [p for p in config.validate() if "turning this on" not in p]
    if not config.platforms:
        problems.insert(0, "Choose at least one platform first.")
    if problems:
        return see_other(f"/automation/{schedule_id}", error="Nothing was sent. " + " ".join(problems))

    options = automation_service._options_for(config)
    options.pop(automation_service.AUTOMATION_FLAG, None)
    post = ScheduledPost(
        source="manual",
        content_type=config.content_type,
        platforms=config.platforms,
        options=options,
        scheduled_time=utcnow(),
        cooldown_days=config.cooldown_days,
        max_retries=0,
        status="pending",
        schedule_id=schedule.id,
    )
    db.add(post)
    await db.commit()
    await db.refresh(post)
    post_id = post.id
    claimed = await scheduler_service.claim(db, post_id)
    if claimed is None:
        return see_other(f"/automation/{schedule_id}", error="The post could not be started.")
    outcome = await scheduler_service.run_claimed(db, claimed)
    if outcome is None:
        return see_other(
            f"/automation/{schedule_id}",
            error=f"Post #{post_id} raised an unexpected error and is marked failed. See the logs.",
        )
    if outcome.status in ("posted", "partial"):
        sent = ", ".join(outcome.succeeded)
        note = f" ({', '.join(outcome.failed)} failed)" if outcome.failed else ""
        return see_other(f"/automation/{schedule_id}", message=f"Post #{post_id} sent to {sent}{note}.")
    return see_other(
        f"/automation/{schedule_id}",
        error=f"Post #{post_id} did not go out: {outcome.message or outcome.status}.",
    )


# --- Preview --------------------------------------------------------------------


@router.post("/api/automation/preview")
async def preview_automation(
    request: Request,
    count: int = Form(6),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Preview the schedule as currently filled in, without saving it.

    Read-only: nothing is stored, nothing is scheduled, and no quote's
    rotation state is touched. The runs are the ones saving would make --
    start and end dates included -- and a clash with another schedule that is
    on is reported as saving would report it.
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

    schedule_id = form_values.digits(form.get("schedule_id"))
    existing = await _load(db, schedule_id) if schedule_id is not None else None
    config.enabled = True  # preview what it would do once on
    trial = _trial(existing, config)

    pool = _pool(config)
    caps = registry.text_caps(config.platforms)
    times: list[datetime] = []
    when = automation_service.next_run(trial, config)
    requested = max(1, min(count, 20))
    limit = min(requested, config.end_posts) if config.end_kind == "posts" else requested
    while when is not None and len(times) < limit:
        times.append(when)
        when = automation_service.next_run(trial, config, after=when)

    chosen: list[int] = []
    recent: list[int] = []
    rows = []
    for when in times:
        quote = await quote_service.select_quote(
            db,
            cooldown_days=config.cooldown_days,
            pool=pool,
            rotation=config.rotation,
            recent_authors=recent,
            exclude_ids=set(chosen),
            **caps,
        )
        if quote is None:
            rows.append(
                {"when": when.isoformat(), "quote": None, "author": None,
                 "note": "Out of quotes: this run would be skipped."}
            )
            continue
        chosen.append(quote.id)
        if quote.author_id in recent:
            recent.remove(quote.author_id)
        recent.append(quote.author_id)
        rows.append(
            {
                "when": when.isoformat(),
                "quote": quote.text[:110] + ("…" if len(quote.text) > 110 else ""),
                "author": quote.author.name if quote.author else None,
                "note": None,
            }
        )

    status = await quote_service.pool_status(
        db, cooldown_days=config.cooldown_days, pool=pool, **caps
    )
    per_month = occurrences_per_month(config.recurrence)
    clash = None
    if config.platforms:
        found = schedule_clash.find_clash(trial, config, await automation_service.list_schedules(db))
        clash = found.message() if found else None

    return JSONResponse(
        {
            "ok": True,
            "summary": describe_recurrence(config.recurrence),
            "window": automation_service.describe_window(trial, config),
            "rows": rows,
            # Fewer runs than asked for: the schedule ends inside the preview.
            "ends": len(times) < requested,
            "pool": {"available": status.available_now, "total": status.total_active, "authors": status.authors},
            "posts_per_month": round(per_month, 1),
            # How long the pool lasts at this rate. None when the schedule
            # posts so rarely that the number would be meaningless.
            "days_of_runway": (round(status.available_now * 30 / per_month) if per_month else None),
            "clash": clash,
        }
    )
