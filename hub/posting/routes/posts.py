"""Composing, scheduling, cancelling and retrying posts.

Every mutation keeps the scheduler in step: creating or rescheduling a post
registers its one-shot job, cancelling removes it. The database stays the
source of truth, so a restart rebuilds the same job set.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import Author, ScheduledPost
from app.redirects import see_other
from app.security import require_login
from app.templating import templates
from app.timeutils import parse_local_input, utcnow
from app.uploads import UploadRejected, discard, save_upload
from services import automation_service, posting_service, settings_service
from services.platforms import registry
from services.recurrence import is_valid_recurrence, next_occurrence
from services.scheduler_service import scheduler_service

logger = logging.getLogger(__name__)
router = APIRouter(tags=["posts"])

ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

#: Values the content_type ENUM accepts. Anything else reaches the INSERT and
#: comes back as a 500 rather than a message the operator can act on.
#: Instagram and Facebook both stop at ten; nothing here sends more.
MAX_POST_IMAGES = 10

CONTENT_TYPES = ("custom_text", "quote", "quote_image", "news_link", "video", "image")


def _optional_int(raw: str | None) -> int | None:
    """A form field that is either blank or a number. None means neither."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


@router.get("/compose", response_class=HTMLResponse)
async def compose_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    error: str | None = None,
    created: int | None = None,
    _user: str = Depends(require_login),
):
    platform_cards = []
    for name, cls in registry.ADAPTERS.items():
        creds = await registry.load_credentials(db, name)
        platform_cards.append(
            {
                "key": name,
                "display_name": cls.display_name,
                "max_text_length": cls.max_text_length,
                "requires_headline": cls.requires_headline,
                "supports_images": cls.supports_images,
                "notes": cls.notes,
                "options": cls.post_option_fields,
                "configured": cls(creds).has_credentials(),
            }
        )

    authors = (
        (await db.execute(select(Author).order_by(Author.name))).scalars().all()
    )

    return templates.TemplateResponse(
        request,
        "compose.html",
        {
            "platforms": platform_cards,
            "authors": authors,
            "error": error,
            "created": created,
            "default_cooldown": await settings_service.default_cooldown_days(db),
        },
    )


async def _save_uploads(files: list[UploadFile]) -> list[str]:
    """Store uploaded images under MEDIA_ROOT/uploads and return their paths.

    All or nothing: a rejection part-way through takes the earlier files with
    it, rather than leaving them on disk with nothing referencing them.
    """
    settings.ensure_media_dirs()
    saved: list[str] = []

    try:
        for upload in files:
            if not upload or not upload.filename:
                continue
            target = await save_upload(
                upload,
                directory=settings.uploads_dir,
                allowed_types=ALLOWED_IMAGE_TYPES,
                max_bytes=settings.max_upload_mb * 1024 * 1024,
            )
            saved.append(str(target))
    except BaseException:
        discard(saved)
        raise

    return saved


def _collect_platforms(form) -> dict[str, dict]:
    """Read the platform checkboxes and their per-platform option inputs.

    Options arrive as ``opt__<platform>__<field>``.
    """
    selected = form.getlist("platforms")
    result: dict[str, dict] = {}

    for platform in selected:
        options: dict[str, str] = {}
        prefix = f"opt__{platform}__"
        for key, value in form.multi_items():
            if key.startswith(prefix):
                text = (value or "").strip()
                if text:
                    options[key[len(prefix) :]] = text
        result[platform] = options

    return result


@router.post("/compose")
async def create_post(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()

    content_type = form.get("content_type") or "custom_text"
    platforms = _collect_platforms(form)
    when_raw = (form.get("scheduled_time") or "").strip()
    post_now = form.get("post_now") == "on"
    recurrence = (form.get("recurrence") or "").strip() or None
    force_dry_run = form.get("force_dry_run") == "on"

    image_paths: list[str] = []

    def fail(message: str):
        # Whatever this attempt already wrote has nothing referencing it once
        # we redirect, and nothing else ever cleans it up.
        discard(image_paths)
        return see_other("/compose", error=message)

    if not platforms:
        return fail("Select at least one platform.")

    if recurrence and not is_valid_recurrence(recurrence):
        return fail(f"{recurrence!r} is not a valid cron expression or pattern.")

    if content_type not in CONTENT_TYPES:
        return fail(f"{content_type!r} is not a kind of post.")

    if content_type == "image" and recurrence:
        # The photo is deleted once the post goes out, so a second run would
        # have nothing to send.
        return fail("An image post goes out once; it cannot repeat on a schedule.")

    # --- When ---
    if post_now:
        scheduled_time = utcnow()
    elif recurrence and not when_raw:
        scheduled_time = next_occurrence(recurrence)
        if scheduled_time is None:
            return fail("Could not work out the first run from that schedule.")
    else:
        try:
            scheduled_time = parse_local_input(when_raw)
        except ValueError:
            return fail("Enter a valid date and time.")
        if scheduled_time is None:
            return fail("Choose when this should go out.")

    # --- What ---
    try:
        image_paths.extend(await _save_uploads(form.getlist("images")))
    except UploadRejected as exc:
        return fail(str(exc))

    if content_type == "image":
        if not image_paths:
            return fail("Attach the image to post.")
        if len(image_paths) > MAX_POST_IMAGES:
            return fail(
                f"An image post takes at most {MAX_POST_IMAGES} images; "
                f"this one has {len(image_paths)}."
            )

    options: dict = {}
    if image_paths:
        options["image_paths"] = image_paths
    image_alt = (form.get("image_alt") or "").strip()
    if content_type == "image" and image_alt:
        options["image_alt"] = image_alt[:1000]

    custom_text = (form.get("custom_text") or "").strip() or None
    headline = (form.get("custom_headline") or "").strip() or None
    quote_id = None
    source = "manual"

    if content_type in ("quote", "quote_image"):
        source = "recurring_quote" if recurrence else "manual"
        options["image_preset"] = form.get("image_preset") or "square"
        author_id = _optional_int(form.get("author_id"))
        if author_id is None and (form.get("author_id") or "").strip():
            return fail("That author is not a valid choice.")
        if author_id is not None:
            options["author_id"] = author_id
        quote_id = _optional_int(form.get("quote_id"))
        if quote_id is None and (form.get("quote_id") or "").strip():
            return fail("That quote is not a valid choice.")
    elif not custom_text and not image_paths:
        return fail("Write something, or attach an image.")

    fallback_cooldown = await settings_service.default_cooldown_days(db)
    cooldown_raw = (form.get("cooldown_days") or "").strip()
    try:
        cooldown_days = max(0, int(cooldown_raw))
    except ValueError:
        cooldown_days = fallback_cooldown

    post = ScheduledPost(
        source=source,
        content_type=content_type,
        quote_id=quote_id,
        custom_text=custom_text,
        custom_headline=headline,
        platforms=platforms,
        options=options or None,
        scheduled_time=scheduled_time,
        recurrence=recurrence,
        cooldown_days=cooldown_days,
        status="pending",
    )
    db.add(post)
    await db.commit()
    await db.refresh(post)

    if post_now:
        # Run it inline so the operator sees the result immediately rather
        # than watching a row sit at "pending".
        claimed = await scheduler_service.claim(db, post.id)
        if claimed is not None:
            await posting_service.execute_post(
                db, claimed, force_dry_run=force_dry_run
            )
            if post.recurrence:
                await scheduler_service.materialise_next(db, claimed)
    else:
        scheduler_service.register(post.id, post.scheduled_time)

    return see_other("/", created=post.id)


@router.post("/api/posts/{post_id}/cancel")
async def cancel_post(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    post = await db.get(ScheduledPost, post_id)
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)

    if post.status not in ("pending", "processing"):
        return JSONResponse(
            {"error": f"Post is {post.status}; only pending posts can be cancelled."},
            status_code=400,
        )

    # The Automation page's own series. Cancelling just this row would leave
    # the saved configuration saying "enabled" while the page showed "Off", and
    # startup reconciliation would then start it again -- so turn the schedule
    # off properly rather than half-way.
    if post.recurrence and (post.options or {}).get(automation_service.AUTOMATION_FLAG):
        config = await settings_service.get_quote_automation(db)
        config.enabled = False
        await settings_service.save_quote_automation(db, config)
        await automation_service.apply(db, config)
        logger.info("Quote schedule turned off by cancelling post %s", post_id)
        return JSONResponse(
            {"ok": True, "status": "cancelled", "automation_disabled": True}
        )

    leftovers = posting_service.image_post_files(post)
    post.status = "cancelled"
    await db.commit()
    scheduler_service.unregister(post_id)
    # Nothing will send it now, and nothing else ever removes the photo.
    discard([str(path) for path in leftovers])

    logger.info("Post %s cancelled", post_id)
    return JSONResponse({"ok": True, "status": "cancelled"})


@router.post("/api/posts/{post_id}/retry")
async def retry_post(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Re-attempt a failed post now.

    Only the platforms that have not already succeeded are tried again, so a
    retry after a partial failure cannot double-post.
    """
    post = await db.get(ScheduledPost, post_id)
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)

    if post.status not in ("failed", "partial", "skipped", "cancelled"):
        return JSONResponse(
            {"error": f"Post is {post.status}; nothing to retry."}, status_code=400
        )

    post.status = "pending"
    post.scheduled_time = utcnow()
    post.error_message = None
    await db.commit()

    claimed = await scheduler_service.claim(db, post_id)
    if claimed is None:
        return JSONResponse({"error": "Could not claim the post."}, status_code=409)

    outcome = await posting_service.execute_post(db, claimed)
    return JSONResponse(
        {
            "ok": outcome.status in ("posted", "partial"),
            "status": outcome.status,
            "succeeded": outcome.succeeded,
            "failed": outcome.failed,
            "message": outcome.message,
        }
    )


@router.post("/api/posts/{post_id}/reschedule")
async def reschedule_post(
    post_id: int,
    scheduled_time: str = Form(...),
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    post = await db.get(ScheduledPost, post_id)
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)

    if post.status != "pending":
        return JSONResponse(
            {"error": f"Post is {post.status}; only pending posts can be moved."},
            status_code=400,
        )

    try:
        when = parse_local_input(scheduled_time)
    except ValueError:
        return JSONResponse({"error": "Invalid date and time"}, status_code=400)

    post.scheduled_time = when
    await db.commit()

    # Moves the existing job rather than leaving a stale one behind.
    scheduler_service.register(post_id, when)

    return JSONResponse({"ok": True, "scheduled_time": when.isoformat()})
