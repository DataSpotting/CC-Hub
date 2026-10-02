"""The news curator's API: how an approved story becomes a post here.

The curator (DataSpotting/CC-news-curator) runs on the operator's PC; this app
stays the only thing that holds platform credentials and posts. It hands over
one story at a time and asks afterwards how it went. Everything here needs the
curator's bearer token (``require_curator_token``), never the dashboard login.

Validation runs the text through ``posting_service.shape_for_platform`` -- the
same step a real send uses -- so "this fits" here means it will fit when sent:
the link placed in the text or held back for a comment, hashtags fitted, each
platform's own way of counting characters.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import PostLog, PublishedPost, ScheduledPost
from app.security import require_curator_token
from app.timeutils import utcnow
from app.uploads import UploadRejected, discard, save_upload
from services import image_service, posting_service
from services.platforms import registry
from services.platforms.base import PlatformError, PostContent
from services.scheduler_service import scheduler_service

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/curator",
    tags=["curator"],
    dependencies=[Depends(require_curator_token)],
)

SOURCE = "news_curator"
MAX_TEXT = 5_000
MAX_LINK = 2_048
#: A requested time this close (either way) means "now". A little either side
#: absorbs clock drift between the operator's PC and the droplet.
NOW_TOLERANCE = timedelta(minutes=1)
#: Further in the past than this is refused rather than posted at once: the
#: operator asked for a time, and "it already went out" would be a surprise.
PAST_TOLERANCE = timedelta(minutes=5)
MAX_AHEAD = timedelta(days=366)
#: Instagram and Facebook stop at ten; each platform's own limit is checked
#: by its adapter, as for a Compose post.
MAX_IMAGES = 10
#: Same types Compose takes, so a curator photo goes out by the same code.
ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class CuratorPost(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=64)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    link: str = Field(min_length=1, max_length=MAX_LINK)
    headline: str | None = Field(default=None, max_length=280)
    hashtags: list[str] = Field(default_factory=list, max_length=10)
    topic: str | None = Field(default=None, max_length=100)
    #: {"bluesky": {}, "facebook": {"link_placement": "comment"}}
    platforms: dict[str, dict[str, Any]] = Field(min_length=1)
    #: Which article and outlet this is about, kept in the post's history.
    source: str | None = Field(default=None, max_length=255)
    #: When to post; omitted means now. The post then waits here, on the
    #: droplet's own scheduler, so the operator's PC can be off by then.
    scheduled_time: datetime | None = None
    #: media_ids from POST /api/curator/media, in the order they should show.
    images: list[str] = Field(default_factory=list, max_length=MAX_IMAGES)
    validate_only: bool = False


class Reschedule(BaseModel):
    scheduled_time: datetime


def resolve_time(raw: datetime | None, now: datetime) -> tuple[datetime | None, str | None]:
    """A requested time as naive UTC, or why it cannot be used.

    Naive input is read as UTC (the curator sends UTC); aware input is
    converted. Missing or within a minute of now is now.
    """
    # Whole seconds: MySQL's DATETIME rounds microseconds, which can put
    # "now" half a second into the future.
    current = now.replace(microsecond=0)
    if raw is None:
        return current, None
    when = raw.astimezone(UTC).replace(tzinfo=None) if raw.tzinfo else raw
    if when < now - PAST_TOLERANCE:
        return None, "That time has already passed."
    if when > now + MAX_AHEAD:
        return None, "That time is more than a year away."
    if when < now + NOW_TOLERANCE:
        return current, None
    return when.replace(microsecond=0), None


def _is_web_link(link: str) -> bool:
    try:
        parts = urlsplit(link.strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def resolve_images(media_ids: list[str]) -> tuple[list[Path], list[str]]:
    """The uploaded files these ids name, and the ids that name nothing.

    An id is the bare file name ``save_upload`` generated. Anything with a
    path in it is refused outright rather than resolved, so an id can never
    reach outside the uploads directory.
    """
    found: list[Path] = []
    unknown: list[str] = []
    for media_id in media_ids:
        name = str(media_id)
        if not name or name != Path(name).name or name.startswith("."):
            unknown.append(name)
            continue
        path = settings.uploads_dir / name
        if path.is_file():
            found.append(path)
        else:
            unknown.append(name)
    return found, unknown


async def _check_with(
    db: AsyncSession, body: CuratorPost, images: list[Path]
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Each platform's verdict on this post, and the platforms mapping to store."""
    content = PostContent(
        image_paths=list(images or []),
        text=body.text.strip(),
        headline=(body.headline or None),
        link=body.link.strip(),
        hashtags=list(body.hashtags),
        topic=body.topic or None,
    )
    verdicts: dict[str, dict[str, Any]] = {}
    platforms = posting_service.normalise_platforms(body.platforms)

    for name, options in platforms.items():
        if name not in registry.ADAPTERS:
            verdicts[name] = {"ok": False, "error": f"Unknown platform {name!r}."}
            continue
        adapter = await registry.get_adapter(db, name)
        # Under a dry run the real adapter is wrapped; its credentials still
        # say whether a live send could happen.
        real = getattr(adapter, "wrapped", None) or adapter
        if not settings.dry_run and not real.has_credentials():
            # get_adapter would quietly stand a dry run in for it, and the
            # curator would report a post as sent that went nowhere.
            verdicts[name] = {
                "ok": False,
                "error": f"{real.display_name} has no credentials stored here.",
            }
            continue

        shaped = posting_service.shape_for_platform(content, adapter, options)
        verdict: dict[str, Any] = {
            "ok": True,
            "link_placement": shaped.link_placement,
            "length": adapter.text_length(shaped.content.text),
            "limit": adapter.max_text_length,
            "hashtags": shaped.tags_added,
        }
        try:
            adapter.validate(shaped.content, shaped.options)
        except PlatformError as exc:
            verdict.update(ok=False, error=exc.message)
        verdicts[name] = verdict

    return verdicts, platforms


async def _check(
    db: AsyncSession, body: CuratorPost, images: list[Path] | None = None
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Each platform's verdict on this post, and the platforms mapping to store.

    Photos are judged as they will be sent: a send never uses the private
    upload but a public JPEG made from it (``content_builder``), and Threads
    and Instagram refuse anything else. Those copies are named after the post,
    which does not exist yet, so the check makes throwaway ones and removes
    them again.
    """
    if not images:
        return await _check_with(db, body, [])

    stand_ins = [
        settings.generated_dir / f"curator-check-{uuid.uuid4().hex}-{index}.jpg"
        for index in range(len(images))
    ]
    try:
        for original, copy in zip(images, stand_ins, strict=True):
            await asyncio.to_thread(image_service.make_public_jpeg, original, copy)
        return await _check_with(db, body, stand_ins)
    finally:
        discard([str(path) for path in stand_ins])


def _summary(post: ScheduledPost) -> dict[str, Any]:
    return {
        "id": post.id,
        "status": post.status,
        "scheduled_time": post.scheduled_time.isoformat() if post.scheduled_time else None,
    }


@router.get("/platforms")
async def platforms(db: AsyncSession = Depends(get_db)):
    """What the curator may target, and the rules it should draft for."""
    items = []
    for name, cls in registry.ADAPTERS.items():
        configured = cls(await registry.load_credentials(db, name)).has_credentials()
        items.append(
            {
                "name": name,
                "display_name": cls.display_name,
                "configured": configured or settings.dry_run,
                "max_text_length": cls.max_text_length,
                "max_images": cls.max_images,
                "uses_hashtags": cls.uses_hashtags,
                "requires_headline": cls.requires_headline,
                "link_placement": (
                    "comment" if cls.link_in_comment_default
                    else "card" if cls.supports_link_card else "post"
                ),
                "supports_link_card": cls.supports_link_card,
                "supports_link_comment": cls.supports_link_comment,
                "options": [f.key for f in cls.post_option_fields],
            }
        )
    return {"dry_run": settings.dry_run, "platforms": items}


@router.post("/posts")
async def create_post(body: CuratorPost, db: AsyncSession = Depends(get_db)):
    if not _is_web_link(body.link):
        return JSONResponse(
            {"error": "The link must be an http(s) address.", "platforms": {}},
            status_code=422,
        )

    # A key already used means this is a retry of a hand-off that did arrive:
    # answer with that post, whatever this body says.
    existing = await db.scalar(
        select(ScheduledPost).where(ScheduledPost.external_ref == body.idempotency_key)
    )
    if existing is not None and not body.validate_only:
        return JSONResponse({**_summary(existing), "duplicate": True}, status_code=200)

    when, time_error = resolve_time(body.scheduled_time, utcnow())
    if time_error:
        return JSONResponse({"error": time_error, "platforms": {}}, status_code=422)

    images, unknown = resolve_images(body.images)
    if unknown:
        # Named so the curator can upload those again: housekeeping clears
        # uploads no post refers to, and a hand-off can come long after.
        return JSONResponse(
            {
                "error": "Some images are not here any more; upload them again.",
                "unknown_images": unknown,
                "platforms": {},
            },
            status_code=422,
        )

    verdicts, platforms = await _check(db, body, images)
    ok = all(v["ok"] for v in verdicts.values())
    if body.validate_only:
        return JSONResponse({"ok": ok, "platforms": verdicts}, status_code=200)
    if not ok:
        return JSONResponse(
            {"error": "Not every platform would accept this post.", "platforms": verdicts},
            status_code=422,
        )

    options: dict[str, Any] = {"link": body.link.strip()}
    if body.hashtags:
        options["hashtags"] = list(body.hashtags)
    if body.topic:
        options["topic"] = body.topic
    options["news"] = {"link": body.link.strip(), "source": body.source}
    if images:
        # Where news_link posts read their photos from, as from Compose; the
        # post deletes them once it has gone out.
        options["image_paths"] = [str(path) for path in images]

    post = ScheduledPost(
        source=SOURCE,
        content_type="news_link",
        custom_text=body.text.strip(),
        custom_headline=(body.headline or None),
        platforms=platforms,
        options=options,
        scheduled_time=when,
        status="pending",
        external_ref=body.idempotency_key,
    )
    db.add(post)
    try:
        await db.commit()
    except IntegrityError:
        # Two copies of the same hand-off raced; the other one inserted.
        await db.rollback()
        existing = await db.scalar(
            select(ScheduledPost).where(ScheduledPost.external_ref == body.idempotency_key)
        )
        if existing is None:
            raise
        return JSONResponse({**_summary(existing), "duplicate": True}, status_code=200)

    await db.refresh(post)
    scheduler_service.register(post.id, post.scheduled_time)
    logger.info("Curator post %s accepted for %s", post.id, ", ".join(platforms))
    return JSONResponse({**_summary(post), "platforms": verdicts}, status_code=201)


@router.post("/media")
async def upload_media(image: UploadFile = File(...)):
    """Store one photo for a post to come. Returns the id the post names it by.

    Uploaded on its own, ahead of the post, so the JSON hand-off and its
    idempotency key stay as they were and a retried hand-off sends no photo
    twice.
    """
    settings.ensure_media_dirs()
    try:
        target = await save_upload(
            image,
            directory=settings.uploads_dir,
            allowed_types=ALLOWED_IMAGE_TYPES,
            max_bytes=settings.max_upload_mb * 1024 * 1024,
        )
    except UploadRejected as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    logger.info("Curator image stored as %s", target.name)
    return JSONResponse({"media_id": target.name}, status_code=201)


@router.get("/posts")
async def post_statuses(
    ids: str = Query(..., description="Comma-separated post ids"),
    db: AsyncSession = Depends(get_db),
):
    """How each post went, per platform. Curator posts only."""
    wanted = []
    for raw in ids.split(","):
        raw = raw.strip()
        if raw.isdigit():
            wanted.append(int(raw))
    wanted = wanted[:200]
    if not wanted:
        return {"posts": []}

    posts = (
        await db.scalars(
            select(ScheduledPost).where(
                ScheduledPost.id.in_(wanted), ScheduledPost.source == SOURCE
            )
        )
    ).all()
    published = (
        await db.scalars(
            select(PublishedPost)
            .where(PublishedPost.post_id.in_([p.id for p in posts]))
            .order_by(PublishedPost.id)
        )
    ).all()
    logs = (
        await db.scalars(
            select(PostLog)
            .where(PostLog.post_id.in_([p.id for p in posts]))
            .order_by(PostLog.id)
        )
    ).all()

    answer = []
    for post in posts:
        per_platform: dict[str, dict[str, Any]] = {}
        # The latest log row per platform says where it stands now...
        for log in logs:
            if log.post_id == post.id:
                per_platform[log.platform] = {
                    "status": log.status,
                    "error": log.error_message,
                    "attempt": log.attempt_number,
                }
        # ...and a history row, where there is one, says where it went live.
        for row in published:
            if row.post_id == post.id:
                entry = per_platform.setdefault(row.platform, {})
                entry.update(
                    status="success",
                    error=None,
                    external_id=row.external_id,
                    permalink=row.permalink,
                    posted_at=row.posted_at.isoformat() if row.posted_at else None,
                    link_comment=(row.extra or {}).get("link_comment"),
                )
        answer.append(
            {
                **_summary(post),
                "posted_at": post.posted_at.isoformat() if post.posted_at else None,
                "error": post.error_message,
                "platforms": per_platform,
            }
        )
    return {"posts": answer}


@router.post("/posts/{post_id}/reschedule")
async def reschedule(post_id: int, body: Reschedule, db: AsyncSession = Depends(get_db)):
    """Move a curator post that has not gone out yet."""
    post = await db.get(ScheduledPost, post_id)
    if post is None or post.source != SOURCE:
        return JSONResponse({"error": "No such curator post."}, status_code=404)
    if post.status != "pending":
        return JSONResponse(
            {"error": f"Post is {post.status}; only a pending post can be moved."},
            status_code=409,
        )
    when, time_error = resolve_time(body.scheduled_time, utcnow())
    if time_error:
        return JSONResponse({"error": time_error}, status_code=422)
    post.scheduled_time = when
    await db.commit()
    # Moves the existing job rather than adding a second one.
    scheduler_service.register(post_id, when)
    return _summary(post)


@router.post("/posts/{post_id}/cancel")
async def cancel(post_id: int, db: AsyncSession = Depends(get_db)):
    post = await db.get(ScheduledPost, post_id)
    if post is None or post.source != SOURCE:
        return JSONResponse({"error": "No such curator post."}, status_code=404)
    if post.status != "pending":
        return JSONResponse(
            {"error": f"Post is {post.status}; only a pending post can be cancelled."},
            status_code=409,
        )
    post.status = "cancelled"
    await db.commit()
    scheduler_service.unregister(post_id)
    return {"id": post_id, "status": "cancelled"}
