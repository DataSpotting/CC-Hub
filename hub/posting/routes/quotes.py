"""Quotes, authors and recurring schedules."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.config import settings
from app.database import get_db
from app.models import Author, AuthorImage, Quote, ScheduledPost
from app.security import require_login
from app.templating import templates
from app.timeutils import utcnow
from services import quote_service
from services.posting_service import normalise_platforms
from services.scheduler_service import (
    is_valid_cron,
    preview_occurrences,
    scheduler_service,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["quotes"])

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


# --- Quotes -----------------------------------------------------------------


@router.get("/quotes", response_class=HTMLResponse)
async def quotes_page(
    request: Request,
    q: str = "",
    author_id: int | None = None,
    show: str = "active",
    message: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    query = select(Quote).options(joinedload(Quote.author))

    if show != "all":
        query = query.where(Quote.status == show)
    if author_id:
        query = query.where(Quote.author_id == author_id)
    if q.strip():
        # LIKE rather than MATCH: the FULLTEXT index needs whole words and a
        # minimum token length, which makes partial typing feel broken.
        term = f"%{q.strip()}%"
        query = query.where(or_(Quote.text.like(term), Author.name.like(term))).join(
            Author, Quote.author_id == Author.id
        )

    quotes = (
        (await db.execute(query.order_by(Quote.id.desc()).limit(200)))
        .unique()
        .scalars()
        .all()
    )

    authors = (await db.execute(select(Author).order_by(Author.name))).scalars().all()
    pool = await quote_service.pool_status(db, cooldown_days=180)

    return templates.TemplateResponse(
        request,
        "quotes.html",
        {
            "quotes": quotes,
            "authors": authors,
            "q": q,
            "author_id": author_id,
            "show": show,
            "pool": pool,
            "message": message,
            "now": utcnow(),
        },
    )


@router.post("/quotes/add")
async def add_quotes(
    text: str = Form(...),
    author_name: str = Form(...),
    bulk: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Add one quote, or several at once.

    In bulk mode each non-empty line becomes its own quote, which is how a
    pasted list of quotes actually arrives.
    """
    try:
        author = await quote_service.get_or_create_author(db, author_name)
    except ValueError as exc:
        return RedirectResponse(
            f"/quotes?message={exc}", status_code=status.HTTP_303_SEE_OTHER
        )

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
    if skipped:
        message += f" Skipped {skipped} already present."

    return RedirectResponse(
        f"/quotes?message={message}", status_code=status.HTTP_303_SEE_OTHER
    )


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
    from services import image_service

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

    return JSONResponse(
        {
            "ok": True,
            # Cache-bust so a re-render is actually shown.
            "url": f"{card.url}?v={int(utcnow().timestamp())}",
            "used_author_photo": card.author_image_id is not None,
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
    message: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    authors = (
        (
            await db.execute(
                select(Author).options(joinedload(Author.images)).order_by(Author.name)
            )
        )
        .unique()
        .scalars()
        .all()
    )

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
        {"authors": authors, "quote_counts": counts, "message": message},
    )


@router.post("/authors/add")
async def add_author(
    name: str = Form(...),
    biography: str = Form(""),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    try:
        author = await quote_service.get_or_create_author(db, name)
    except ValueError as exc:
        return RedirectResponse(
            f"/authors?message={exc}", status_code=status.HTTP_303_SEE_OTHER
        )

    if biography.strip():
        author.biography = biography.strip()
    await db.commit()

    return RedirectResponse(
        f"/authors?message=Saved {author.name}.", status_code=status.HTTP_303_SEE_OTHER
    )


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
        return RedirectResponse(
            "/authors?message=No such author", status_code=status.HTTP_303_SEE_OTHER
        )

    settings.ensure_media_dirs()
    author_dir = settings.author_images_dir / str(author_id)
    author_dir.mkdir(parents=True, exist_ok=True)
    limit = settings.max_upload_mb * 1024 * 1024

    added = 0
    problems: list[str] = []

    for upload in images or []:
        if not upload or not upload.filename:
            continue

        suffix = ALLOWED_IMAGE_TYPES.get(upload.content_type or "")
        if suffix is None:
            problems.append(f"{upload.filename}: needs to be JPEG, PNG or WebP")
            continue

        data = await upload.read()
        if len(data) > limit:
            problems.append(f"{upload.filename}: over {settings.max_upload_mb} MB")
            continue

        target = author_dir / f"{uuid.uuid4().hex}{suffix}"
        target.write_bytes(data)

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

    return RedirectResponse(
        f"/authors?message={message}", status_code=status.HTTP_303_SEE_OTHER
    )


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


@router.get("/recurring", response_class=HTMLResponse)
async def recurring_page(
    request: Request,
    message: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Live recurring series.

    Exactly one pending row exists per series at a time, so the pending rows
    with a recurrence *are* the list of series.
    """
    series = (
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
        .unique()
        .scalars()
        .all()
    )

    authors = (await db.execute(select(Author).order_by(Author.name))).scalars().all()

    return templates.TemplateResponse(
        request,
        "recurring.html",
        {
            "series": series,
            "authors": authors,
            "message": message,
            "platforms_of": normalise_platforms,
            "registered": scheduler_service.registered_post_ids(),
        },
    )


@router.post("/api/recurring/preview")
async def preview_recurring(
    recurrence: str = Form(...),
    cooldown_days: int = Form(180),
    author_id: str = Form(""),
    count: int = Form(5),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Show the next N fire times and which quotes would be chosen.

    Read-only: it registers nothing and records nothing. Quote selection is
    simulated by excluding each pick from the next round, which is what the
    real sequence does through last_posted.
    """
    if not is_valid_cron(recurrence):
        return JSONResponse(
            {"error": f"{recurrence!r} is not a valid cron expression."},
            status_code=400,
        )

    count = max(1, min(count, 20))
    times = preview_occurrences(recurrence, count)

    author = int(author_id) if author_id.strip() else None
    chosen: list[int] = []
    rows = []

    for when in times:
        quote = await quote_service.select_quote(
            db,
            cooldown_days=cooldown_days,
            author_id=author,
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
                "quote": quote.text[:120] + ("…" if len(quote.text) > 120 else ""),
                "author": quote.author.name if quote.author else None,
                "note": None,
            }
        )

    pool = await quote_service.pool_status(db, cooldown_days=cooldown_days, author_id=author)

    return JSONResponse(
        {
            "ok": True,
            "rows": rows,
            "pool": {"available": pool.available_now, "total": pool.total_active},
        }
    )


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

    post.status = "cancelled"
    post.recurrence = None
    await db.commit()
    scheduler_service.unregister(post_id)

    logger.info("Recurring series ended at post %s", post_id)
    return JSONResponse({"ok": True})
