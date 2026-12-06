"""How an approved story from the curator becomes a post here.

The curator (``hub/curator``) drafts and approves; this part stays the only one that holds
platform credentials and posts. It used to hand stories over by HTTP (``/api/curator/*``,
with its own token, a wake-up ping and a separate photo upload), when the two were apps on
different machines. In the hub it calls these functions in the same process
(``hub.curator.handoff``), each with a session of this part's own.

What the HTTP contract guaranteed still holds, because the curator relies on it:
- **A hand-off is idempotent through ``scheduled_posts.external_ref``**, a unique column. The
  curator sends a post again under the same key when it cannot tell whether the first one
  arrived (the process stopped between the two commits); the second answers with the first.
- **Validation runs the text through ``posting_service.shape_for_platform``** -- the same step
  a real send uses -- so "this fits" means it will fit when sent.
- **A refusal says why, per platform** (:class:`HandoffRefused`), and the curator puts the post
  back in its drafts with the reasons.

The two parts keep separate sessions (and so separate transactions): the curator's row and
this one are committed one after the other, the key making the second commit safe to repeat.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hub.core import tones as summary_tones
from hub.posting.config import settings
from hub.posting.models import (
    EngagementSnapshot,
    PostLog,
    PostTest,
    PublishedPost,
    ScheduledPost,
)
from hub.posting.services import post_check, posting_service
from hub.posting.services.content_builder import (
    TOPIC_FORBIDDEN,
    extras_for,
    part_meta,
    thread_options,
)
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PostContent
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.timeutils import utcnow
from hub.posting.uploads import UploadRejected, _verify_image

logger = logging.getLogger(__name__)


class HandoffRefused(Exception):
    """The post (or the change to it) was refused. ``platforms`` says why, per platform.

    ``kind`` is what the HTTP API answered with a status code: ``invalid`` (the post itself,
    422), ``conflict`` (it has already gone out or been cancelled, 409) or ``not_found``.
    ``unknown_images`` names photos this part no longer has, which storing again fixes.
    """

    def __init__(self, message: str, *, kind: str = "invalid",
                 platforms: dict[str, Any] | None = None,
                 unknown_images: list[str] | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.platforms = platforms or {}
        self.unknown_images = list(unknown_images or [])


SOURCE = "news_curator"
MAX_TEXT = 5_000
MAX_LINK = 2_048
#: A requested time this close (either way) means "now": the curator stamps its time a
#: moment before the post is stored here.
NOW_TOLERANCE = timedelta(minutes=1)
#: Further in the past than this is refused rather than posted at once: the
#: operator asked for a time, and "it already went out" would be a surprise.
PAST_TOLERANCE = timedelta(minutes=5)
MAX_AHEAD = timedelta(days=366)
#: Instagram and Facebook stop at ten; each platform's own limit is checked
#: by its adapter, as for a Compose post.
MAX_IMAGES = 10
#: As many posts as Compose lets a thread have.
MAX_THREAD_PARTS = 25
MAX_LINKS = 10
#: Same types Compose takes, so a curator photo goes out by the same code.
ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class ThreadPartMeta(BaseModel):
    """One post of a thread beyond its words, aligned with ``thread``."""

    #: Positions in the post's ``images`` (0 is the first) that go on this post.
    #: A photo no post claims goes on the first.
    images: list[int] = Field(default_factory=list, max_length=MAX_IMAGES)
    hashtags: list[str] = Field(default_factory=list, max_length=10)
    #: A Threads topic for this post alone.
    topic: str | None = Field(default=None, max_length=100)


class CuratorAB(BaseModel):
    """This post is one version of an A/B test the curator made.

    Both versions carry the same ``ref``: the first hand-off makes the test, the
    second joins it, and a retried hand-off changes nothing.
    """

    ref: str = Field(min_length=8, max_length=64)
    label: Literal["A", "B"]
    #: What the test changes (``ab_tests.CHANGE_KINDS``); anything else is "other".
    change: str = Field(max_length=30)
    name: str | None = Field(default=None, max_length=200)
    #: What this version is ("no photo", "new wording: as a question").
    description: str | None = Field(default=None, max_length=300)
    expectation: str | None = Field(default=None, max_length=2000)


class CuratorPost(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=64)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    #: The story's link. None for a post that is the operator's own summary or
    #: commentary: still a curator post, tied to its story, with no link sent.
    link: str | None = Field(default=None, max_length=MAX_LINK)
    #: More links after the story's own, placed with [link 2], [link 3]... in
    #: the text, or closing the post where none is typed.
    links: list[str] = Field(default_factory=list, max_length=MAX_LINKS)
    headline: str | None = Field(default=None, max_length=280)
    hashtags: list[str] = Field(default_factory=list, max_length=10)
    topic: str | None = Field(default=None, max_length=100)
    #: {"bluesky": {}, "facebook": {"link_placement": "comment"}}
    platforms: dict[str, dict[str, Any]] = Field(min_length=1)
    #: Which article and outlet this is about, kept in the post's history.
    source: str | None = Field(default=None, max_length=255)
    #: When to post; omitted means now. The post then waits on posting's scheduler.
    scheduled_time: datetime | None = None
    #: media ids from ``store_photo``, in the order they should show.
    images: list[str] = Field(default_factory=list, max_length=MAX_IMAGES)
    #: The posts of a thread as the operator split them; ``text`` is then
    #: ignored for their joined form. Two or more, or none.
    thread: list[str] = Field(default_factory=list, max_length=MAX_THREAD_PARTS)
    #: Per post of ``thread``, in the same order (a shorter list leaves the
    #: rest plain): its photos, hashtags and Threads topic.
    thread_meta: list[ThreadPartMeta] = Field(default_factory=list, max_length=MAX_THREAD_PARTS)
    #: Thread the text only where a platform's limit makes it too long.
    auto_thread: bool = False
    thread_numbered: bool = False
    #: In a thread, the link on the "first" post or at the end of the "last".
    thread_link: Literal["first", "last"] = "first"
    ab: CuratorAB | None = None
    #: A summary's tone, as the curator's ``curator/tones.py`` names it (the same keys
    #: as ``hub/core/tones.py``). An unknown key is dropped, not refused: it
    #: only labels the post for the metrics app.
    summary_tone: str | None = Field(default=None, max_length=20)
    validate_only: bool = False

    def link_or_none(self) -> str | None:
        return (self.link or "").strip() or None

    def extra_links(self) -> list[str]:
        return [link.strip() for link in self.links if link and link.strip()]

    def thread_parts(self) -> list[str]:
        parts = [p.strip() for p in self.thread if p and p.strip()]
        if len(parts) >= 2:
            return parts
        return [self.full_text()] if self.auto_thread else []

    def thread_settings(self) -> list[dict]:
        """``thread_meta`` for the posts ``thread_parts`` keeps -- a blank part
        is dropped with its settings -- or an empty list when none has any."""
        if len([p for p in self.thread if p and p.strip()]) < 2:
            return []
        kept: list[dict] = []
        for index, part in enumerate(self.thread):
            if not (part and part.strip()):
                continue
            own = self.thread_meta[index] if index < len(self.thread_meta) else None
            kept.append(part_meta(own.model_dump() if own else None))
        return kept if any(kept) else []

    def thread_meta_problem(self, image_count: int) -> str | None:
        """Why ``thread_meta`` cannot be used, or None. Said, not healed: the
        curator should know a topic or photo it asked for was not taken."""
        for number, own in enumerate(self.thread_meta, start=1):
            late = [i for i in own.images if not 0 <= i < image_count]
            if late:
                return (
                    f"Post {number} of the thread names photo {late[0] + 1}, "
                    f"but {image_count} were sent."
                )
            topic = " ".join((own.topic or "").split())
            if len(topic) > 50 or any(c in topic for c in TOPIC_FORBIDDEN):
                return f"Post {number}: a Threads topic is at most 50 characters and cannot contain #, a period or &."
        return None

    def full_text(self) -> str:
        parts = [p.strip() for p in self.thread if p and p.strip()]
        return "\n\n".join(parts) if len(parts) >= 2 else self.text.strip()


def resolve_time(raw: datetime | None, now: datetime) -> tuple[datetime | None, str | None]:
    """A requested time as naive UTC, or why it cannot be used.

    Naive input is read as UTC (the curator sends UTC); aware input is
    converted. Missing or within a minute of now is now.
    """
    # Whole seconds: MySQL's DATETIME rounded microseconds, which could put
    # "now" half a second into the future. PostgreSQL keeps them, but times
    # stay whole seconds, like the rows imported from MySQL.
    current = now.replace(microsecond=0)
    if raw is None:
        return current, None
    try:
        when = raw.astimezone(UTC).replace(tzinfo=None) if raw.tzinfo else raw
    except OverflowError:
        # The last moments of year 9999 in a zone behind UTC have no UTC.
        return None, "That time is more than a year away."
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

    An id is the bare file name ``store_photo`` generated. Anything with a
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


async def _own_copies(db: AsyncSession, images: list[Path]) -> list[Path]:
    """The photos for a new post, each a file no other post refers to.

    A media id can be named by two hand-offs -- the curator re-sending a story
    under a new key after the first was cancelled, say -- and a post deletes
    its photos once it has gone out (or is cancelled). Shared, the first post
    to go took the second's photo with it, and the second went out without it.
    So a photo another post already holds is copied, as Duplicate does.
    """
    owned: list[Path] = []
    for path in images:
        taken = await db.scalar(
            select(ScheduledPost.id)
            .where(ScheduledPost.options["image_paths"].contains([str(path)]))
            .limit(1)
        )
        if taken is None:
            owned.append(path)
            continue
        copy = settings.uploads_dir / f"{uuid.uuid4().hex}{path.suffix.lower()}"
        await asyncio.to_thread(shutil.copyfile, path, copy)
        owned.append(copy)
    return owned


async def _check(
    db: AsyncSession, body: CuratorPost, images: list[Path] | None = None
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Each platform's verdict on this post, and the platforms mapping to store."""
    content = PostContent(
        image_paths=list(images or []),
        text=body.full_text(),
        headline=(body.headline or None),
        link=body.link_or_none(),
        links=[link for link in [body.link_or_none(), *body.extra_links()] if link],
        hashtags=list(body.hashtags),
        topic=body.topic or None,
        thread=body.thread_parts(),
        thread_numbered=body.thread_numbered,
        thread_link_last=body.thread_link == "last",
        **extras_for(
            thread_options({"thread": {"parts": body.thread_parts(), "meta": body.thread_settings()}})
            if body.thread_settings() else None,
            dict(enumerate(images or [])),
        ),
    )
    platforms = posting_service.normalise_platforms(body.platforms)
    verdicts = await post_check.check_platforms(
        db, content, platforms, require_credentials=True, scratch_prefix="curator-check"
    )
    return verdicts, platforms


def _summary(post: ScheduledPost) -> dict[str, Any]:
    return {
        "id": post.id,
        "status": post.status,
        "scheduled_time": post.scheduled_time.isoformat() if post.scheduled_time else None,
    }


async def platforms(db: AsyncSession) -> dict[str, Any]:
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
                "supports_threads": getattr(cls, "supports_threads", False),
                "options": [f.key for f in cls.post_option_fields],
            }
        )
    return {"dry_run": settings.dry_run, "platforms": items}


def _read(payload: dict[str, Any]) -> CuratorPost:
    """The hand-off as a ``CuratorPost``; a malformed one is the post's fault."""
    try:
        return CuratorPost.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        raise HandoffRefused(f"{where}: {first.get('msg')}" if where else str(first.get("msg"))) from exc


async def hand_over(db: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
    """Check a post and, unless ``validate_only``, store and schedule it.

    Returns ``{"ok", "platforms"}`` for a check (``ok`` False is an answer, not a refusal);
    otherwise the post's ``id``, ``status`` and ``scheduled_time``, with ``platforms`` (each
    platform's verdict) for a new post or ``duplicate`` True for one this key already made.
    Raises :class:`HandoffRefused` for anything that cannot be stored as sent.
    """
    body = _read(payload)
    if any(not _is_web_link(extra) for extra in body.links):
        raise HandoffRefused("Every link must be an http(s) address.")
    if body.link_or_none() is not None and not _is_web_link(body.link):
        raise HandoffRefused("The link must be an http(s) address.")

    # A key already used means this is a repeat of a hand-off that did arrive:
    # answer with that post, whatever this body says.
    existing = await db.scalar(
        select(ScheduledPost).where(ScheduledPost.external_ref == body.idempotency_key)
    )
    if existing is not None and not body.validate_only:
        return {**_summary(existing), "duplicate": True}

    when, time_error = resolve_time(body.scheduled_time, utcnow())
    if time_error:
        raise HandoffRefused(time_error)

    if body.ab is not None:
        ab_problem = await _ab_problem(db, body)
        if ab_problem:
            raise HandoffRefused(ab_problem)

    images, unknown = resolve_images(body.images)
    if unknown:
        # Named so the curator can store those again: housekeeping clears
        # uploads no post refers to, and a hand-off can come long after.
        raise HandoffRefused("Some images are not here any more; store them again.",
                             unknown_images=unknown)

    problem = body.thread_meta_problem(len(images))
    if problem:
        raise HandoffRefused(problem)

    verdicts, platforms = await _check(db, body, images)
    ok = all(v["ok"] for v in verdicts.values())
    if body.validate_only:
        return {"ok": ok, "platforms": verdicts}
    if not ok:
        raise HandoffRefused("Not every platform would accept this post.", platforms=verdicts)

    images = await _own_copies(db, images)
    link = body.link_or_none()
    options: dict[str, Any] = {"link": link} if link else {}
    if body.extra_links():
        options["links"] = body.extra_links()
    if body.hashtags:
        options["hashtags"] = list(body.hashtags)
    if body.topic:
        options["topic"] = body.topic
    options["news"] = {"link": link, "source": body.source}
    if body.summary_tone in summary_tones.TONES:
        options["summary_tone"] = body.summary_tone
    parts = [p.strip() for p in body.thread if p and p.strip()]
    if len(parts) >= 2:
        options["thread"] = {"parts": parts, "numbered": body.thread_numbered}
        if body.thread_settings():
            options["thread"]["meta"] = body.thread_settings()
    elif body.auto_thread:
        options["auto_thread"] = True
        if body.thread_numbered:
            options["thread_numbered"] = True
    if link and (len(parts) >= 2 or body.auto_thread) and body.thread_link == "last":
        options["thread_link"] = "last"
    if images:
        # Where news_link posts read their photos from, as from Compose; the
        # post deletes them once it has gone out.
        options["image_paths"] = [str(path) for path in images]

    post = ScheduledPost(
        source=SOURCE,
        content_type="news_link",
        custom_text=body.full_text(),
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
        return {**_summary(existing), "duplicate": True}

    await db.refresh(post)
    scheduler_service.register(post.id, post.scheduled_time)
    logger.info("Curator post %s accepted for %s", post.id, ", ".join(platforms))
    if body.ab is not None:
        post_id = post.id
        try:
            await _join_test(db, body.ab, post_id)
        except Exception:
            # The post is accepted and scheduled; a test that could not be
            # recorded must not turn that into a failure the curator retries.
            await db.rollback()
            logger.exception("Curator post %s could not join A/B test %s", post_id, body.ab.ref)
        post = await db.get(ScheduledPost, post_id)
    return {**_summary(post), "platforms": verdicts}


async def _ab_problem(db: AsyncSession, body: CuratorPost) -> str | None:
    """Why this version cannot be filed into its test, before anything is made."""
    from hub.posting.services import ab_tests

    if len(body.platforms) != 1:
        return "An A/B test goes to one platform, so both versions reach the same followers."
    existing = await db.scalar(select(PostTest).where(PostTest.external_ref == body.ab.ref))
    if existing is None:
        try:
            await ab_tests.check_room(db, list(body.platforms), utcnow())
        except ab_tests.TestError as exc:
            return str(exc)
    return None


async def _join_test(db: AsyncSession, ab: CuratorAB, post_id: int) -> None:
    """File the post into its test, making the test if this is the first version."""
    from hub.posting.services import ab_tests

    test = await db.scalar(select(PostTest.id).where(PostTest.external_ref == ab.ref))
    if test is None:
        try:
            made = await ab_tests.create_test(
                db,
                name=ab.name or "A/B test from the curator",
                change_kind=ab.change if ab.change in ab_tests.CHANGE_KINDS else "other",
                expectation=ab.expectation,
                variants=[("A", None), ("B", None)],
                now=utcnow(),
                source="curator",
                external_ref=ab.ref,
            )
            await db.commit()
            test = made.id
        except IntegrityError:
            # The other version's hand-off made it a moment ago.
            await db.rollback()
            test = await db.scalar(select(PostTest.id).where(PostTest.external_ref == ab.ref))
    loaded = await ab_tests.load_test(db, test)
    variant = ab_tests.variant_by_label(loaded, ab.label)
    if ab.description and not variant.description:
        variant.description = ab.description
    await ab_tests.add_scheduled(db, loaded, ab.label, post_id)
    await db.commit()


async def store_photo(source: Path, content_type: str) -> str:
    """Copy one of the curator's photos here for a post to come. Returns its media id.

    The id is the bare file name in the uploads folder, which ``hand_over`` reads back. A
    copy, not the curator's own file: a post deletes its photos once it has gone out, and the
    curator keeps its draft's. Checked as Compose's uploads are (type, size, decodable).
    """
    suffix = ALLOWED_IMAGE_TYPES.get(content_type)
    if suffix is None:
        raise HandoffRefused(f"Photo refused: unsupported type {content_type!r}.")
    try:
        size = source.stat().st_size
    except OSError as exc:
        raise HandoffRefused(f"Photo refused: {source.name} cannot be read ({exc}).") from exc
    if size == 0:
        raise HandoffRefused(f"Photo refused: {source.name} is empty.")
    if size > settings.max_upload_mb * 1024 * 1024:
        raise HandoffRefused(f"Photo refused: {source.name} is over the {settings.max_upload_mb} MB limit.")
    settings.ensure_media_dirs()
    target = settings.uploads_dir / f"{uuid.uuid4().hex}{suffix}"
    try:
        await asyncio.to_thread(shutil.copyfile, source, target)
        await asyncio.to_thread(_verify_image, target, source.name)
    except UploadRejected as exc:
        target.unlink(missing_ok=True)
        raise HandoffRefused(f"Photo refused: {exc}") from exc
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    logger.info("Curator image stored as %s", target.name)
    return target.name


ENGAGEMENT_METRICS = ("likes", "reposts", "replies", "quotes", "views", "saves")
#: As many as one status answer covered over HTTP; the curator asks in batches of this.
MAX_STATUS_IDS = 200


async def statuses(db: AsyncSession, ids: list[int]) -> list[dict[str, Any]]:
    """How each post went, per platform. Curator posts only; other ids are left out."""
    wanted = [int(i) for i in ids][:MAX_STATUS_IDS]
    if not wanted:
        return []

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

    readings: dict[int, list[EngagementSnapshot]] = {}
    if published:
        for snap in (
            await db.scalars(
                select(EngagementSnapshot)
                .where(EngagementSnapshot.published_post_id.in_([r.id for r in published]))
                .order_by(EngagementSnapshot.fetched_at)
            )
        ).all():
            readings.setdefault(snap.published_post_id, []).append(snap)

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
                    # How it did: every reading so far (1, 7, 15 and 30 days
                    # after it went out; 0 is a refresh), for the curator to
                    # keep as training data. A number is null where the
                    # platform does not report it.
                    live=row.status == "live",
                    engagement=[
                        {
                            "checkpoint": snap.checkpoint,
                            "fetched_at": snap.fetched_at.isoformat(),
                            **{m: getattr(snap, m) for m in ENGAGEMENT_METRICS},
                        }
                        for snap in readings.get(row.id, [])
                    ],
                )
        answer.append(
            {
                **_summary(post),
                "posted_at": post.posted_at.isoformat() if post.posted_at else None,
                "error": post.error_message,
                "platforms": per_platform,
                # The wording as it stands here. The operator can edit a curator
                # post on posting's edit page; ``edited_at`` says they did, and the
                # curator then keeps this as the approved text.
                "content": {
                    "text": post.custom_text,
                    "headline": post.custom_headline,
                    # A thread's posts as they stand, so a split changed here
                    # is kept too; empty for a single post.
                    "thread": (thread_options(post.options) or {}).get("parts", []),
                    # Each post's photos (positions in the story's photos),
                    # hashtags and topic; empty entries for a plain post.
                    "thread_meta": (thread_options(post.options) or {}).get("meta", []),
                    "platforms": posting_service.normalise_platforms(post.platforms),
                    "edited_at": (post.options or {}).get("edited_at"),
                },
            }
        )
    return answer


async def _pending_curator_post(db: AsyncSession, post_id: int, doing: str) -> ScheduledPost:
    post = await db.get(ScheduledPost, post_id)
    if post is None or post.source != SOURCE:
        raise HandoffRefused("No such curator post.", kind="not_found")
    if post.status != "pending":
        raise HandoffRefused(
            f"Post is {post.status}; only a pending post can be {doing}.", kind="conflict"
        )
    return post


async def reschedule(db: AsyncSession, post_id: int, scheduled_time: datetime) -> dict[str, Any]:
    """Move a curator post that has not gone out yet."""
    post = await _pending_curator_post(db, post_id, "moved")
    when, time_error = resolve_time(scheduled_time, utcnow())
    if time_error:
        raise HandoffRefused(time_error)
    post.scheduled_time = when
    await db.commit()
    # Moves the existing job rather than adding a second one.
    scheduler_service.register(post_id, when)
    return _summary(post)


async def cancel(db: AsyncSession, post_id: int) -> dict[str, Any]:
    post = await _pending_curator_post(db, post_id, "cancelled")
    post.status = "cancelled"
    await db.commit()
    scheduler_service.unregister(post_id)
    return {"id": post_id, "status": "cancelled"}
