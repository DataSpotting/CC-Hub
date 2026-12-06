"""Quotes, authors and recurring schedules."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from hub.posting import form_values
from hub.posting.config import settings
from hub.posting.database import get_db
from hub.posting.models import (
    AUTHOR_FIELDS,
    Author,
    AuthorImage,
    Quote,
    QuoteSchedule,
    ScheduledPost,
)
from hub.posting.redirects import see_other
from hub.posting.security import require_login
from hub.posting.services import (
    image_service,
    quote_history,
    quote_import,
    quote_search,
    quote_service,
    settings_service,
    wikipedia_images,
)
from hub.posting.services.platforms import registry
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.templating import templates
from hub.posting.timeutils import to_utc, utcnow
from hub.posting.uploads import UploadRejected, save_upload

logger = logging.getLogger(__name__)
router = APIRouter(tags=["quotes"])

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


# --- Quotes -----------------------------------------------------------------


QUOTES_PAGE_SIZE = 20

#: What the "per page" box offers. Anything else falls back to the default.
QUOTES_PAGE_SIZES = (20, 50, 100)


#: Sorts that need the history aggregate joined in.
_HISTORY_SORTS = frozenset({"most_posted", "least_posted", "recently_posted"})


def _local_day(value: str) -> datetime | None:
    """A date box's ``YYYY-MM-DD`` as the start of that local day, in UTC.
    Blank, unreadable or absurd (year 9999, whose next day does not exist)
    means no limit, never an error."""
    parsed = form_values.day(value)
    return to_utc(datetime.combine(parsed, datetime.min.time())) if parsed else None


#: Longer than anything was ever posted, and inside what date arithmetic takes.
MAX_LAST_DAYS = 36_500


def _optional_int(value: str) -> int | None:
    """A form's number box: blank or junk means no limit, never an error."""
    return form_values.digits(value)


@router.get("/quotes", response_class=HTMLResponse)
async def quotes_page(
    request: Request,
    q: str = "",
    author_id: str = "",
    field: str = "",
    min_chars: str = "",
    max_chars: str = "",
    sort: str = "",
    posted: str = "",
    platform: str = "",
    last_days: str = "",
    posted_from: str = "",
    posted_to: str = "",
    show: str = "active",
    page: int = 1,
    per_page: int = QUOTES_PAGE_SIZE,
    message: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    # The length boxes arrive as text: an empty one is "no limit", which an
    # ``int | None`` parameter would turn into a 422 instead.
    author_filter = _optional_int(author_id) or None
    min_length = _optional_int(min_chars)
    max_length = _optional_int(max_chars)

    # Built once and applied to both the count and the page itself, so the
    # two can never drift out of step with each other.
    filters = []
    needs_author_join = False
    if show != "all":
        filters.append(Quote.status == show)
    if author_filter:
        filters.append(Quote.author_id == author_filter)
    if field == "none":
        filters.append(Author.field.is_(None))
        needs_author_join = True
    elif field in AUTHOR_FIELDS:
        filters.append(Author.field == field)
        needs_author_join = True
    else:
        field = ""
    if min_length is not None:
        filters.append(Quote.char_count >= min_length)
    if max_length is not None:
        filters.append(Quote.char_count <= max_length)
    search = quote_search.parse_query(q)
    if search:
        # LIKE rather than MATCH -- see services/quote_search.py for why.
        filters.extend(quote_search.conditions(search))
        needs_author_join = True

    # Posted / never posted, from the history table, optionally narrowed to one
    # platform and a time window. The window applies *inside* the aggregate, so
    # "posted to Instagram in the last 7 days" counts only that.
    posted = posted if posted in ("yes", "never") else ""
    platform = platform if platform in registry.ADAPTERS else ""
    days = min(_optional_int(last_days) or 0, MAX_LAST_DAYS) or None
    since = utcnow() - timedelta(days=days) if days else None
    from_day = _local_day(posted_from)
    to_day = _local_day(posted_to)
    if from_day is not None:
        since = max(since, from_day) if since else from_day
    until = to_day + timedelta(days=1) if to_day is not None else None
    window = quote_history.HistoryWindow(platform=platform, since=since, until=until)
    windowed = bool(platform or since or until)

    history = None
    if posted or windowed or sort in _HISTORY_SORTS:
        history = quote_history.aggregate(window)
    if posted == "yes" or (windowed and not posted):
        # A platform or date range alone means "posted within it".
        filters.append(Quote.id.in_(select(history.c.quote_id)))
    elif posted == "never":
        filters.append(Quote.id.not_in(select(history.c.quote_id)))

    count_query = select(func.count(Quote.id))
    list_query = select(Quote).options(joinedload(Quote.author))
    if needs_author_join:
        # A quote has at most one author, so this join can never fan a row
        # out into more than one -- COUNT(Quote.id) stays accurate without
        # needing DISTINCT.
        count_query = count_query.join(Author, Quote.author_id == Author.id)
        list_query = list_query.join(Author, Quote.author_id == Author.id)
    for condition in filters:
        count_query = count_query.where(condition)
        list_query = list_query.where(condition)

    # Counted before the page is sliced off, on the same filters -- this is
    # what tells the operator "there are more than what's on screen" and
    # drives how many pages the pager offers.
    total = (await db.execute(count_query)).scalar_one()

    per_page = per_page if per_page in QUOTES_PAGE_SIZES else QUOTES_PAGE_SIZE
    page = max(1, page)
    total_pages = max(1, -(-total // per_page))  # ceiling division
    page = min(page, total_pages)

    times = func.coalesce(history.c.times, 0) if history is not None else None
    order = {
        "longest": (Quote.char_count.desc(), Quote.id.desc()),
        "shortest": (Quote.char_count.asc(), Quote.id.desc()),
    }.get(sort)
    if order is None and history is not None and sort in _HISTORY_SORTS:
        order = {
            "most_posted": (times.desc(), Quote.id.desc()),
            "least_posted": (times.asc(), Quote.id.desc()),
            "recently_posted": (history.c.last.desc().nulls_last(), Quote.id.desc()),
        }[sort]
        list_query = list_query.outerjoin(history, history.c.quote_id == Quote.id)
    order = order or (Quote.id.desc(),)

    quotes = (
        (
            await db.execute(
                list_query.order_by(*order)
                .limit(per_page)
                .offset((page - 1) * per_page)
            )
        )
        .unique()
        .scalars()
        .all()
    )

    quote_histories = await quote_history.for_quotes(db, [quote.id for quote in quotes])

    authors = (await db.execute(select(Author).order_by(Author.name))).scalars().all()
    cooldown = await settings_service.default_cooldown_days(db)
    pool = await quote_service.pool_status(db, cooldown_days=cooldown)

    return templates.TemplateResponse(
        request,
        "quotes.html",
        {
            "quotes": quotes,
            "authors": authors,
            "q": q,
            "author_id": author_filter,
            "field": field,
            "author_fields": AUTHOR_FIELDS,
            "min_chars": min_length if min_length is not None else "",
            "max_chars": max_length if max_length is not None else "",
            "sort": sort,
            "posted": posted,
            "platform": platform,
            "platform_names": registry.platform_names(),
            "last_days": days or "",
            "posted_from": posted_from if from_day is not None else "",
            "posted_to": posted_to if to_day is not None else "",
            "histories": quote_histories,
            "text_limit": registry.tightest_text_limit(list(registry.ADAPTERS)),
            "show": show,
            "page": page,
            "per_page": per_page,
            "page_sizes": QUOTES_PAGE_SIZES,
            "total_pages": total_pages,
            "total": total,
            "pool": pool,
            "message": message,
            "now": utcnow(),
        },
    )


@router.post("/quotes/add")
async def add_quotes(
    text: str = Form(...),
    author_name: str = Form(...),
    biography: str = Form(""),
    field: str = Form(""),
    bulk: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Add one quote, or several at once.

    In bulk mode each non-empty line becomes its own quote, which is how a
    pasted list of quotes actually arrives. A name that is not an author yet
    creates one, with the note and field from the same form -- the Authors page
    no longer has an add form of its own. An author who already exists is left
    as it is: the form hides those boxes for a known name, so anything sent is
    stale, and quietly overwriting a curated author would be worse than
    ignoring it.
    """
    chosen_field = field.strip()
    if chosen_field and chosen_field not in AUTHOR_FIELDS:
        # The loader forgives old data; a submitted value must be a known one.
        return see_other("/quotes", message=f"{chosen_field!r} is not a known field.")

    try:
        author, created = await quote_service.get_or_create_author_flagged(db, author_name)
    except ValueError as exc:
        return see_other("/quotes", message=str(exc))

    if created:
        author.biography = biography.strip() or None
        author.field = chosen_field or None

    lines = (
        [line.strip() for line in text.splitlines() if line.strip()]
        if bulk == "on"
        else [text.strip()]
    )

    existing = set(
        (
            await db.execute(select(Quote.text).where(Quote.author_id == author.id))
        )
        .scalars()
        .all()
    )

    added = skipped = 0
    for line in lines:
        if not line:
            continue
        if line in existing:
            skipped += 1
            continue
        db.add(Quote(text=line, author_id=author.id, status="active"))
        existing.add(line)
        added += 1

    await db.commit()

    message = f"Added {added} quote(s) for {author.name}."
    if created:
        message += " New author created."
    if skipped:
        message += f" Skipped {skipped} already present."

    return see_other("/quotes", message=message)


@router.post("/quotes/import")
async def import_quotes_csv(
    file: UploadFile = File(...),
    preview: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Load a CSV of quotes, matching its columns by header name."""
    limit = settings.max_upload_mb * 1024 * 1024
    # Read one byte past the limit rather than the whole thing: checking the
    # size after an unbounded read would already have held it all in memory.
    data = await file.read(limit + 1)

    if len(data) > limit:
        return see_other(
            "/quotes", message=f"That file is over the {settings.max_upload_mb} MB limit."
        )
    if not data:
        return see_other("/quotes", message="That file is empty.")

    try:
        report = await quote_import.import_csv(
            db, data, preview_only=(preview == "on")
        )
    except quote_import.ImportProblem as exc:
        # The message quotes the file's own headers back, so it can contain
        # anything -- a "#" or "&" in a column name would mangle a raw query.
        return see_other("/quotes", message=str(exc))

    message = report.summary()
    if report.problems:
        message += " First problems: " + " ".join(report.problems)

    return see_other("/quotes", message=message)


@router.post("/api/quotes/{quote_id}/status")
async def set_quote_status(
    quote_id: int,
    new_status: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    if new_status not in ("active", "archived", "inactive"):
        return JSONResponse({"error": "Invalid status"}, status_code=400)

    quote = await db.get(Quote, quote_id)
    if quote is None:
        return JSONResponse({"error": "No such quote"}, status_code=404)

    quote.status = new_status
    await db.commit()
    return JSONResponse({"ok": True, "status": new_status})


@router.post("/api/quotes/{quote_id}/reset-cooldown")
async def reset_cooldown(
    quote_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Clear a quote's last_posted so the rotation can pick it up again."""
    quote = await db.get(Quote, quote_id)
    if quote is None:
        return JSONResponse({"error": "No such quote"}, status_code=404)

    quote.last_posted = None
    await db.commit()
    return JSONResponse({"ok": True})


@router.post("/api/quotes/{quote_id}/preview-card")
async def preview_card(
    quote_id: int,
    preset: str = Form("square"),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Render a quote card without posting it.

    Uses force=True so tweaking the design shows up immediately instead of
    returning the cached file. Rotation counters are untouched: previewing
    must not consume an author photo's turn.
    """
    quote = (
        await db.execute(
            select(Quote).options(joinedload(Quote.author)).where(Quote.id == quote_id)
        )
    ).unique().scalar_one_or_none()

    if quote is None:
        return JSONResponse({"error": "No such quote"}, status_code=404)

    try:
        card = await image_service.render_quote_card(
            db, quote=quote, preset=preset, force=True
        )
    except image_service.ImageRenderError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)

    # Three states, not two: "a photo was selected but would not decode" is
    # not the same as "this author has no photos", and the operator cannot
    # tell them apart from a card that simply has no photo on it.
    if card.background_used:
        photo_status = "used"
    elif card.author_image_id is not None:
        photo_status = "unusable"
    else:
        photo_status = "none"

    return JSONResponse(
        {
            "ok": True,
            # Cache-bust so a re-render is actually shown.
            "url": f"{card.url}?v={int(utcnow().timestamp())}",
            "photo_status": photo_status,
        }
    )


@router.post("/api/quotes/{quote_id}/delete")
async def delete_quote(
    quote_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    referenced = (
        await db.execute(
            select(func.count())
            .select_from(ScheduledPost)
            .where(ScheduledPost.quote_id == quote_id)
        )
    ).scalar_one()

    if referenced:
        return JSONResponse(
            {
                "error": (
                    f"This quote is referenced by {referenced} post(s), so deleting "
                    "it would lose that history. Archive it instead."
                )
            },
            status_code=400,
        )

    await db.execute(delete(Quote).where(Quote.id == quote_id))
    await db.commit()
    return JSONResponse({"ok": True})


# --- Authors ----------------------------------------------------------------


@router.get("/authors", response_class=HTMLResponse)
async def authors_page(
    request: Request,
    author_id: str = "",
    field: str = "",
    photos: str = "",
    attribution: str = "",
    message: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    everyone = (
        (
            await db.execute(
                select(Author).options(joinedload(Author.images)).order_by(Author.name)
            )
        )
        .unique()
        .scalars()
        .all()
    )

    # Blank or unknown values mean "no filter", never an error: these arrive
    # from a GET form and a stale bookmark should still load the page.
    author_filter = _optional_int(author_id) or None
    if field != "none" and field not in AUTHOR_FIELDS:
        field = ""
    photos = photos if photos in ("yes", "no") else ""
    attribution = attribution if attribution in ("required", "none") else ""

    def owed(image: AuthorImage) -> bool:
        return image_service.needs_attribution(image.license)

    authors = []
    shown: dict[int, list[AuthorImage]] = {}
    for author in everyone:
        if author_filter and author.id != author_filter:
            continue
        if field == "none" and author.field:
            continue
        if field and field != "none" and author.field != field:
            continue
        if photos == "yes" and not author.images:
            continue
        if photos == "no" and author.images:
            continue

        images = list(author.images)
        if attribution == "required":
            images = [image for image in images if owed(image)]
            if not images:
                continue
        elif attribution == "none":
            # "No attribution" is about photos, so an author with none has
            # nothing to say here.
            images = [image for image in images if not owed(image)]
            if not images:
                continue
        authors.append(author)
        shown[author.id] = images

    counts = dict(
        (
            await db.execute(
                select(Quote.author_id, func.count())
                .where(Quote.status == "active")
                .group_by(Quote.author_id)
            )
        ).all()
    )

    return templates.TemplateResponse(
        request,
        "authors.html",
        {
            "authors": authors,
            "all_authors": everyone,
            "shown_images": shown,
            "quote_counts": counts,
            "message": message,
            "author_fields": AUTHOR_FIELDS,
            "author_id": author_filter,
            "field": field,
            "photos": photos,
            "attribution": attribution,
            "filtered": bool(author_filter or field or photos or attribution),
            "needs_attribution": image_service.needs_attribution,
            "layouts": image_service.CARD_LAYOUTS,
        },
    )


@router.post("/authors/{author_id}/field")
async def set_author_field(
    author_id: int,
    field: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Change what an author is known for, from the Authors page."""
    author = await db.get(Author, author_id)
    if author is None:
        return see_other("/authors", message="No such author")

    chosen = field.strip()
    if chosen and chosen not in AUTHOR_FIELDS:
        # The loader forgives old data; a submitted value must be a known one.
        return see_other("/authors", message=f"{chosen!r} is not a known field.")

    author.field = chosen or None
    await db.commit()
    return see_other("/authors", message=f"Saved {author.name}.")


@router.post("/api/authors/{author_id}/wikipedia-image")
async def import_wikipedia_image(
    author_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Add the author's Wikipedia lead photo to their pool, if freely licensed."""
    author = await db.get(Author, author_id)
    if author is None:
        return JSONResponse({"error": "No such author"}, status_code=404)

    settings.ensure_media_dirs()

    try:
        async with wikipedia_images.build_client() as client:
            image = await wikipedia_images.import_author_photo(
                db, client, author, max_bytes=settings.max_upload_mb * 1024 * 1024
            )
    except wikipedia_images.AlreadyHavePhoto as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except wikipedia_images.NoFreeImage as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)

    return JSONResponse({"ok": True, "license": image.license})


@router.post("/authors/{author_id}/images")
async def upload_author_images(
    author_id: int,
    images: list[UploadFile] = File(default_factory=list),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Add photos to an author's rotation pool."""
    author = await db.get(Author, author_id)
    if author is None:
        return see_other("/authors", message="No such author")

    settings.ensure_media_dirs()
    author_dir = settings.author_images_dir / str(author_id)
    limit = settings.max_upload_mb * 1024 * 1024

    added = 0
    problems: list[str] = []

    for upload in images or []:
        if not upload or not upload.filename:
            continue

        # One bad file in a batch is reported and skipped; the rest still land.
        try:
            target = await save_upload(
                upload,
                directory=author_dir,
                allowed_types=ALLOWED_IMAGE_TYPES,
                max_bytes=limit,
            )
        except UploadRejected as exc:
            problems.append(str(exc))
            continue

        db.add(
            AuthorImage(
                author_id=author_id,
                image_path=str(target),
                file_name=upload.filename[:255],
            )
        )
        added += 1

    await db.commit()

    message = f"Added {added} image(s) for {author.name}."
    if problems:
        message += " Rejected: " + "; ".join(problems)

    return see_other("/authors", message=message)


@router.post("/api/author-images/{image_id}/delete")
async def delete_author_image(
    image_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    image = await db.get(AuthorImage, image_id)
    if image is None:
        return JSONResponse({"error": "No such image"}, status_code=404)

    path = Path(image.image_path)
    await db.delete(image)
    await db.commit()

    try:
        if path.is_file():
            path.unlink()
    except OSError as exc:
        logger.warning("Removed the row but not the file %s: %s", path, exc)

    return JSONResponse({"ok": True})


@router.post("/api/author-images/{image_id}/focus")
async def set_author_image_focus(
    image_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Save where a photo's crop window sits, or clear it back to the centre.

    Stored per photo because a scheduled card draws from the author's whole
    pool: one post-level setting cannot suit every face in it.
    """
    image = await db.get(AuthorImage, image_id)
    if image is None:
        return JSONResponse({"error": "No such image"}, status_code=404)

    form = await request.form()
    if form.get("reset") == "on":
        image.focus_x = image.focus_y = None
    else:
        try:
            values = [
                min(max(round(form_values.finite(form.get(k))), 0), 100)
                for k in ("focus_x", "focus_y")
            ]
        except (TypeError, ValueError):
            return JSONResponse(
                {"error": "The crop position is a number from 0 to 100."}, status_code=400
            )
        image.focus_x, image.focus_y = values
    await db.commit()
    return JSONResponse({"ok": True, "focus_x": image.focus_x, "focus_y": image.focus_y})


@router.post("/api/authors/{author_id}/delete")
async def delete_author(
    author_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    quote_count = (
        await db.execute(
            select(func.count()).select_from(Quote).where(Quote.author_id == author_id)
        )
    ).scalar_one()

    if quote_count:
        return JSONResponse(
            {
                "error": (
                    f"This author still has {quote_count} quote(s). Delete or "
                    "reassign them first."
                )
            },
            status_code=400,
        )

    author = await db.get(Author, author_id)
    if author is None:
        return JSONResponse({"error": "No such author"}, status_code=404)

    paths = [Path(image.image_path) for image in author.images]
    await db.delete(author)  # cascades to author_images
    await db.commit()

    for path in paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)

    return JSONResponse({"ok": True})


# --- Recurring schedules ----------------------------------------------------


@router.get("/recurring")
async def recurring_redirect(_user: str = Depends(require_login)):
    """The Recurring page became the Automation page.

    Kept as a redirect so an old bookmark still lands somewhere useful.
    """
    return RedirectResponse("/automation", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@router.post("/api/recurring/{post_id}/stop")
async def stop_series(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """End a recurring series.

    Cancelling the pending head is enough: the next occurrence is only created
    when the head fires, so nothing succeeds it.
    """
    post = await db.get(ScheduledPost, post_id)
    if post is None:
        return JSONResponse({"error": "No such series"}, status_code=404)

    # Only the live head of a series can be stopped. Without this any post id
    # would do, so one stale button on an open tab could flip a post that went
    # out last month to 'cancelled' and lose that history.
    if post.status != "pending" or post.recurrence is None:
        return JSONResponse(
            {
                "error": (
                    f"Post {post_id} is {post.status} and is not the live head "
                    "of a series, so there is nothing to stop."
                )
            },
            status_code=400,
        )

    if post.schedule_id is not None:
        # A schedule's series: turn the schedule off, or it would restart.
        from hub.posting.services import automation_service

        schedule = await db.get(QuoteSchedule, post.schedule_id)
        if schedule is not None:
            await automation_service.turn_off(db, schedule)
            return JSONResponse({"ok": True, "automation_disabled": True})

    post.status = "cancelled"
    post.recurrence = None
    await db.commit()
    scheduler_service.unregister(post_id)

    logger.info("Recurring series ended at post %s", post_id)
    return JSONResponse({"ok": True})
