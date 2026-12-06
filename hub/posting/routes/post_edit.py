"""Seeing every scheduled post, and editing, copying or deleting them.

An edit locks the row (``SELECT ... FOR UPDATE``) and re-checks that it is
still ``pending`` before writing. The scheduler's claim is a conditional
``UPDATE ... WHERE status = 'pending'``, so it waits for that lock and then
either claims the edited post or finds it already claimed: an edit can never
land half-way through a send. Uploads are saved *before* the lock is taken, so
no disk work happens while the scheduler might be waiting on it.

What an edit may change depends on who owns the post (``EditRules``):

- The Automation page's own series is changed there and nowhere else -- the
  page owns its schedule, and an edit here would be overwritten by the next
  save of that form.
- A post from the news curator may only move. Its text is the operator's
  approved draft, which the curator keeps as training data; changing it here
  would teach the curator words it never saw. Moving is safe because the
  curator reads the time back on every sync.

Duplicating builds a *new* post from the same form, so any post -- one that
already went out included -- can be copied, changed and scheduled again. A
copy is always the operator's own: it loses the curator's key and the
automation flag, and its photos are copied rather than shared, since sending
or cancelling a post deletes its photos.
"""

from __future__ import annotations

import logging
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, lazyload

from hub.core import threads as thread_marks
from hub.posting.config import settings
from hub.posting.database import get_db
from hub.posting.models import Author, PostLog, Quote, ScheduledPost
from hub.posting.redirects import see_other
from hub.posting.routes.posts import (
    ALLOWED_IMAGE_TYPES,
    MAX_POST_IMAGES,
    TAGGED_TYPES,
    _collect_platforms,
    _keep_in_library,
    _kept_parts,
    _optional_int,
    _save_uploads,
    hashtag_platforms,
    place_photos,
    read_links,
    read_post_hashtags,
    read_thread,
    thread_limits,
)
from hub.posting.security import require_login
from hub.posting.services import (
    automation_service,
    calendar_service,
    content_builder,
    image_service,
    post_check,
    posting_service,
    settings_service,
)
from hub.posting.services.content_builder import copy_variants, post_links, thread_options
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PostContent
from hub.posting.services.recurrence import is_valid_recurrence
from hub.posting.services.scheduler_service import scheduler_service
from hub.posting.templating import templates
from hub.posting.timeutils import parse_local_input, utcnow
from hub.posting.uploads import UploadRejected, discard, save_upload

logger = logging.getLogger(__name__)
router = APIRouter(tags=["post-edit"])

#: A time this far in the past still counts as "now" -- the minute it took to
#: fill in the form. Anything earlier was a mistake, not an intent to post.
PAST_TOLERANCE = timedelta(minutes=1)
#: The furthest a bulk move goes: five years, in each unit it can be typed in.
MAX_SHIFT = {"minutes": 5 * 525_600, "hours": 5 * 8_760, "days": 5 * 365}

#: Types whose words are typed by the operator, as opposed to a quote picked
#: from the rotation when the post fires.
TYPED_TYPES = ("custom_text", "news_link", "image", "custom_card")
#: Types that can carry photos the operator chose (a custom card's one photo is
#: part of its design, which this page does not change).
#: Types whose posts can be a thread: Compose's text posts, and curator posts.
THREAD_TYPES = ("custom_text", "news_link")
PHOTO_TYPES = ("custom_text", "news_link", "quote", "image")
#: Sending these deletes their photos, so they cannot repeat.
ONE_SHOT_TYPES = ("image", "custom_card")

ACTIVE = ("pending", "processing")
FINISHED = ("posted", "partial", "failed", "skipped", "cancelled")


class EditRejected(ValueError):
    """A form that cannot be saved, with a message meant for the operator."""


@dataclass(frozen=True)
class EditRules:
    """What the edit form may change on one post, and why not the rest."""

    editable: bool
    #: A curator post: its words, title, platforms and time can change, but
    #: not its link or photos, which belong to the story it was made from.
    curator: bool = False
    reason: str | None = None


def is_automation_head(post: ScheduledPost) -> bool:
    return bool(post.recurrence) and bool(
        (post.options or {}).get(automation_service.AUTOMATION_FLAG)
    )


def is_curator_post(post: ScheduledPost) -> bool:
    return post.source == "news_curator" and post.external_ref is not None


def edit_rules(post: ScheduledPost) -> EditRules:
    if post.status != "pending":
        return EditRules(
            False,
            reason=f"This post is {post.status}, so it can no longer be changed. "
            "Duplicate it to send something like it again.",
        )
    if is_automation_head(post):
        return EditRules(
            False,
            reason="This is the Automation page's quote schedule. Change it on "
            "the Automation page, which owns it.",
        )
    if is_curator_post(post):
        return EditRules(
            True,
            curator=True,
            reason="This post came from the news curator. Your changes to its "
            "words, title and platforms are sent back to the curator, which "
            "keeps them as the approved text later drafts learn from. Its link "
            "and photos belong to the story and stay as they are.",
        )
    return EditRules(True)


# --- Listing -----------------------------------------------------------------


def post_summary(post: ScheduledPost) -> str:
    """One line saying what a post will send, for lists."""
    if post.content_type in TYPED_TYPES and post.custom_text:
        return post.custom_text
    if post.content_type == "custom_card":
        return ((post.options or {}).get("card") or {}).get("text") or "Quote card"
    if post.quote is not None:
        return post.quote.text
    if post.content_type in ("quote", "quote_image"):
        return "Quote — chosen from the rotation when it fires"
    return post.content_type


@router.get("/posts", response_class=HTMLResponse)
async def scheduled_page(
    request: Request,
    platform: str = "",
    content_type: str = "",
    message: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Every post still to go out, with bulk actions. No cap: the dashboard
    shows the next few, this is where the rest are."""
    query = (
        select(ScheduledPost)
        .options(joinedload(ScheduledPost.quote).joinedload(Quote.author))
        .where(ScheduledPost.status.in_(ACTIVE))
        .order_by(ScheduledPost.scheduled_time, ScheduledPost.id)
    )
    if content_type:
        query = query.where(ScheduledPost.content_type == content_type)
    posts = (await db.execute(query)).unique().scalars().all()
    if platform:
        # JSON keys, so filtered here: there are tens of these, not thousands.
        posts = [p for p in posts if platform in posting_service.normalise_platforms(p.platforms)]

    return templates.TemplateResponse(
        request,
        "posts.html",
        {
            "posts": posts,
            "platform": platform,
            "content_type": content_type,
            "platform_names": {k: cls.display_name for k, cls in registry.ADAPTERS.items()},
            "message": message,
            "error": error,
            "now": utcnow(),
            "platforms_of": posting_service.normalise_platforms,
            "summary_of": post_summary,
            "is_automation_head": is_automation_head,
            "is_curator_post": is_curator_post,
        },
    )


# --- The edit form ----------------------------------------------------------


async def _platform_cards(db: AsyncSession, post: ScheduledPost) -> list[dict]:
    """The platform picker, ticked and filled in from the post."""
    chosen = posting_service.normalise_platforms(post.platforms)
    cards = []
    for name, cls in registry.ADAPTERS.items():
        creds = await registry.load_credentials(db, name)
        cards.append(
            {
                "key": name,
                "display_name": cls.display_name,
                "max_text_length": cls.max_text_length,
                "notes": cls.notes,
                "options": cls.post_option_fields,
                "configured": cls(creds).has_credentials(),
                "selected": name in chosen,
                "option_values": chosen.get(name) or {},
            }
        )
    return cards


def _existing_images(post: ScheduledPost) -> list[dict[str, Any]]:
    """The post's photos, each with a thumbnail url when it can be shown."""
    images = []
    uploads = settings.uploads_dir.resolve()
    for index, raw in enumerate((post.options or {}).get("image_paths") or []):
        path = Path(raw)
        url = None
        try:
            if path.is_file() and path.resolve().is_relative_to(uploads):
                url = "/media/uploads/" + path.resolve().relative_to(uploads).as_posix()
        except OSError:
            url = None
        images.append({"index": index, "name": path.name, "url": url, "present": url is not None})
    return images


async def _render_form(
    request: Request,
    db: AsyncSession,
    post: ScheduledPost,
    *,
    mode: str,
    error: str | None = None,
    status_code: int = 200,
):
    rules = edit_rules(post) if mode == "edit" else EditRules(True)
    thread = thread_options(post.options) if post.content_type in THREAD_TYPES else None
    authors = (await db.execute(select(Author).order_by(Author.name))).scalars().all()
    return templates.TemplateResponse(
        request,
        "post_edit.html",
        {
            "post": post,
            "mode": mode,
            "rules": rules,
            "error": error,
            "platforms": await _platform_cards(db, post),
            "authors": authors,
            "images": _existing_images(post) if post.content_type in PHOTO_TYPES else [],
            "options": post.options or {},
            "typed_types": TYPED_TYPES,
            "photo_types": PHOTO_TYPES,
            "one_shot_types": ONE_SHOT_TYPES,
            "max_upload_mb": settings.max_upload_mb,
            "max_post_images": MAX_POST_IMAGES,
            "automation_head": is_automation_head(post),
            "curator_post": is_curator_post(post),
            "thread": thread,
            "image_parts": {
                image: number
                for number, meta in enumerate((thread or {}).get("meta") or [], start=1)
                for image in meta.get("images", [])
            },
            "thread_limits": thread_limits(),
            "hashtag_platforms": hashtag_platforms(),
            "tagged_types": TAGGED_TYPES,
            "now": utcnow(),
            "card_theme": await settings_service.get_card_theme(db),
            "card_presets": await settings_service.list_card_presets(db),
            "card_style": image_service.DEFAULT_CARD_STYLE,
        },
        status_code=status_code,
    )


async def _load(db: AsyncSession, post_id: int) -> ScheduledPost | None:
    return (
        await db.execute(
            select(ScheduledPost)
            .options(joinedload(ScheduledPost.quote).joinedload(Quote.author))
            .where(ScheduledPost.id == post_id)
        )
    ).unique().scalars().first()


@router.get("/posts/{post_id}/edit", response_class=HTMLResponse)
async def edit_page(
    post_id: int,
    request: Request,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    post = await _load(db, post_id)
    if post is None:
        return see_other("/posts", error=f"Post #{post_id} does not exist.")
    return await _render_form(request, db, post, mode="edit", error=error)


@router.get("/posts/{post_id}/duplicate", response_class=HTMLResponse)
async def duplicate_page(
    post_id: int,
    request: Request,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    post = await _load(db, post_id)
    if post is None:
        return see_other("/posts", error=f"Post #{post_id} does not exist.")
    return await _render_form(request, db, post, mode="copy", error=error)


# --- Reading the form -------------------------------------------------------


@dataclass
class Changes:
    """A validated form, ready to be written to a post."""

    scheduled_time: Any
    platforms: dict[str, dict] = field(default_factory=dict)
    recurrence: str | None = None
    custom_text: str | None = None
    custom_headline: str | None = None
    kept_images: list[int] = field(default_factory=list)
    option_updates: dict[str, Any] = field(default_factory=dict)
    option_removals: set[str] = field(default_factory=set)
    quote_id: int | None = None
    cooldown_days: int | None = None
    #: The thread came from "---" lines in the text, which carry their own photo numbers.
    marked: bool = False


def _read_time(form) -> Any:
    try:
        when = parse_local_input(str(form.get("scheduled_time") or ""))
    except ValueError as exc:
        raise EditRejected("Enter a valid date and time.") from exc
    if when is None:
        raise EditRejected("Choose when this should go out.")
    if when < utcnow() - PAST_TOLERANCE:
        raise EditRejected("That time has already passed. Choose a time from now on.")
    return when


def _is_web_link(link: str) -> bool:
    parts = urlsplit(link)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def read_changes(form, post: ScheduledPost, *, curator: bool) -> Changes:
    """Validate the form against ``post``'s type. Raises EditRejected."""
    changes = Changes(scheduled_time=_read_time(form))

    changes.platforms = _collect_platforms(form)
    if not changes.platforms:
        raise EditRejected("Select at least one platform.")
    unknown = sorted(set(changes.platforms) - set(registry.ADAPTERS))
    if unknown:
        raise EditRejected(f"Unknown platform: {', '.join(unknown)}.")

    # The curator tracks one post per story; a series would be posts it never sent.
    recurrence = None if curator else (str(form.get("recurrence") or "").strip() or None)
    if recurrence and post.content_type in ONE_SHOT_TYPES:
        raise EditRejected("An image post goes out once; it cannot repeat on a schedule.")
    if recurrence and not is_valid_recurrence(recurrence):
        raise EditRejected(f"{recurrence!r} is not a valid cron expression or pattern.")
    changes.recurrence = recurrence

    headline = str(form.get("custom_headline") or "").strip() or None
    if headline and len(headline) > 280:
        raise EditRejected("The title is longer than 280 characters.")
    changes.custom_headline = headline

    if post.content_type in TYPED_TYPES:
        changes.custom_text = str(form.get("custom_text") or "").strip() or None
    if post.content_type in THREAD_TYPES and thread_options(post.options):
        try:
            thread = read_thread(form)
        except ValueError as exc:
            raise EditRejected(str(exc)) from exc
        changes.custom_text = "\n\n".join(thread["parts"])
        changes.option_updates["thread"] = thread
    elif post.content_type == "custom_text" and not curator:
        try:
            marked = thread_marks.thread_from_text(
                changes.custom_text, numbered=form.get("thread_numbered") == "on"
            )
        except ValueError as exc:
            raise EditRejected(str(exc)) from exc
        if marked is not None:
            # "---" lines in the message box make a thread, as on Compose.
            changes.marked = True
            changes.custom_text = "\n\n".join(marked["parts"])
            changes.option_updates["thread"] = marked
            changes.option_removals.add("auto_thread")
        else:
            stray = thread_marks.stray_message(changes.custom_text)
            if stray:
                raise EditRejected(stray)
            if form.get("auto_thread") == "on":
                changes.option_updates["auto_thread"] = True
            else:
                changes.option_removals.add("auto_thread")

    if post.content_type in TAGGED_TYPES and not curator:
        tags = read_post_hashtags(form)
        if tags:
            changes.option_updates["hashtags"] = tags
        else:
            changes.option_removals.add("hashtags")

    existing = len((post.options or {}).get("image_paths") or [])
    if curator:
        changes.kept_images = list(range(existing))
    elif post.content_type in PHOTO_TYPES:
        kept = []
        for raw in form.getlist("keep_images"):
            index = _optional_int(str(raw))
            # Indexes into the post's own list, never paths from the form.
            if index is not None and 0 <= index < existing and index not in kept:
                kept.append(index)
        changes.kept_images = sorted(kept)

    if post.content_type in ("custom_text", "news_link") and not curator:
        try:
            links = read_links(form)
        except ValueError as exc:
            raise EditRejected(str(exc)) from exc
        if links:
            changes.option_updates["links"] = links
        else:
            changes.option_removals.add("links")

    if post.content_type == "news_link" and not curator:
        link = str(form.get("link") or "").strip()
        if not _is_web_link(link):
            raise EditRejected("The link must be an http(s) address.")
        changes.option_updates["link"] = link

    if post.content_type in ("image", "custom_text") and not curator:
        alt = str(form.get("image_alt") or "").strip()
        if alt:
            changes.option_updates["image_alt"] = alt[:1000]
        else:
            changes.option_removals.add("image_alt")

    if post.content_type in ("quote", "quote_image"):
        raw_author = str(form.get("author_id") or "").strip()
        author_id = _optional_int(raw_author)
        if author_id is None and raw_author:
            raise EditRejected("That author is not a valid choice.")
        if author_id is None:
            changes.option_removals.add("author_id")
        else:
            changes.option_updates["author_id"] = author_id
        raw_quote = str(form.get("quote_id") or "").strip()
        changes.quote_id = _optional_int(raw_quote)
        if changes.quote_id is None and raw_quote:
            raise EditRejected("That quote is not a valid choice.")
        try:
            changes.cooldown_days = max(0, int(str(form.get("cooldown_days") or "")))
        except ValueError as exc:
            raise EditRejected("The cooldown must be a whole number of days.") from exc
        if post.content_type == "quote_image":
            changes.option_updates["image_preset"] = image_service.normalise_preset(
                form.get("image_preset")
            )
    return changes


def _keep_part_photos(post: ScheduledPost, thread: dict) -> None:
    """A curator post's photos belong to the story and are not on the form, so
    where they sit in the thread is kept from before -- as long as the thread
    still has the same number of posts to put them on."""
    before = thread_options(post.options)
    if not before or len(before["parts"]) != len(thread["parts"]):
        return
    meta = [dict(m) for m in thread.get("meta") or [{} for _ in thread["parts"]]]
    for entry, old in zip(meta, before["meta"], strict=True):
        if old.get("images"):
            entry["images"] = old["images"]
    if any(meta):
        thread["meta"] = meta


def _require_content(post: ScheduledPost, changes: Changes, image_count: int) -> None:
    """The same "is there anything to send" rules as Compose."""
    if post.content_type == "image":
        if image_count == 0:
            raise EditRejected("An image post needs at least one image.")
        if image_count > MAX_POST_IMAGES:
            raise EditRejected(
                f"An image post takes at most {MAX_POST_IMAGES} images; "
                f"this one has {image_count}."
            )
    elif post.content_type in ("custom_text", "news_link"):
        if not changes.custom_text and image_count == 0:
            raise EditRejected("Write something, or attach an image.")
    elif post.content_type in PHOTO_TYPES and image_count > MAX_POST_IMAGES:
        raise EditRejected(f"A post takes at most {MAX_POST_IMAGES} images.")


def _check_links(post: ScheduledPost, form, options: dict, curator: bool) -> list[str]:
    """The links a Check should place: a curator post's as sent, else the form's."""
    if curator or post.content_type not in ("custom_text", "news_link"):
        return post_links(options)
    try:
        typed = read_links(form)
    except ValueError:
        typed = []
    own = str(form.get("link") or "").strip() if post.content_type == "news_link" else ""
    return [link for link in [own, *typed] if link]


async def _check_quote(db: AsyncSession, quote_id: int | None) -> None:
    if quote_id is not None and await db.get(Quote, quote_id) is None:
        raise EditRejected(f"There is no quote #{quote_id}.")


def _copies_of(post_id: int, count: int) -> list[Path]:
    """The sendable copies a post's photos may already have on disk.

    A send reuses one that exists (so a retry does not redo the work), which
    means a stale copy would go out in place of the photo now at its position.
    """
    files: list[Path] = []
    for index in range(max(1, count)):
        files += copy_variants(post_id, index)
    return files


# --- Saving an edit ---------------------------------------------------------


@router.post("/posts/{post_id}/edit")
async def save_edit(
    post_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    post = await _load(db, post_id)
    if post is None:
        return see_other("/posts", error=f"Post #{post_id} does not exist.")

    rules = edit_rules(post)
    if not rules.editable:
        return see_other(f"/posts/{post_id}/edit", error=rules.reason)
    # The kept photos are positions in this list, read before the lock.
    photos_read = list((post.options or {}).get("image_paths") or [])

    new_paths: list[str] = []
    try:
        changes = read_changes(form, post, curator=rules.curator)
        await _check_quote(db, changes.quote_id)
        if post.content_type in PHOTO_TYPES and not rules.curator:
            new_paths = await _save_uploads(form.getlist("images"))
        _require_content(post, changes, len(changes.kept_images) + len(new_paths))
        thread = changes.option_updates.get("thread")
        if thread is not None:
            if rules.curator:
                _keep_part_photos(post, thread)
            elif changes.marked:
                problem = thread_marks.photo_problem(thread, len(changes.kept_images) + len(new_paths))
                if problem:
                    raise EditRejected(problem)
            else:
                place_photos(form, thread, len(changes.kept_images) + len(new_paths))
        if rules.curator:
            await _check_curator_edit(db, post, changes)
    except (EditRejected, UploadRejected) as exc:
        discard(new_paths)
        return see_other(f"/posts/{post_id}/edit", error=str(exc))

    # Everything slow is done; now take the row and make sure it is still ours.
    await db.rollback()
    locked = (
        await db.execute(
            select(ScheduledPost)
            .where(ScheduledPost.id == post_id)
            .options(lazyload("*"))
            .with_for_update(of=ScheduledPost)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    # The photo list too: another save in between could have removed or
    # reordered photos, and the kept positions would then name other ones.
    if (
        locked is None
        or edit_rules(locked) != rules
        or list((locked.options or {}).get("image_paths") or []) != photos_read
    ):
        # Read before the rollback, which expires the row.
        status = locked.status if locked is not None else "gone"
        await db.rollback()
        discard(new_paths)
        return see_other(
            "/posts",
            error=f"Post #{post_id} changed while you were editing it (it is now "
            f"{status}), so your changes were not saved.",
        )

    locked.scheduled_time = changes.scheduled_time
    released = _apply(locked, changes, new_paths)
    if rules.curator:
        # What the curator's next sync looks for, to take the new wording.
        locked.options = {**(locked.options or {}), "edited_at": utcnow().isoformat()}
    await db.commit()

    scheduler_service.register(post_id, changes.scheduled_time)
    if not locked.recurrence:
        # A series' earlier rows still name these files, and a retry of one
        # would want them; housekeeping removes them once nothing does.
        discard(released)
    logger.info("Post %s edited", post_id)
    message = f"Post #{post_id} saved."
    if new_paths and form.get("keep_in_library") == "on":
        message += " " + await _keep_in_library(db, new_paths, form)
    return see_other("/posts", message=message)


async def _check_curator_edit(db: AsyncSession, post: ScheduledPost, changes: Changes) -> None:
    """Refuse an edit any platform would turn down.

    The curator's hand-off is refused unless every platform would take it, and
    the curator treats a post it handed over as sure to go out; an edit here
    keeps that true rather than turning it into a failure at send time.
    """
    options = post.options or {}
    thread = changes.option_updates.get("thread") or thread_options(options)
    thread = thread_options({"thread": thread}) if thread else None
    parts = thread["parts"] if thread else []
    images = [Path(p) for p in options.get("image_paths") or [] if Path(p).is_file()]
    if not parts and options.get("auto_thread") and changes.custom_text:
        parts = [changes.custom_text]
    content = PostContent(
        text=changes.custom_text or "",
        headline=changes.custom_headline,
        link=options.get("link"),
        links=post_links(options),
        thread=parts,
        thread_numbered=bool(thread["numbered"]) if thread else bool(options.get("thread_numbered")),
        thread_link_last=options.get("thread_link") == "last",
        image_paths=images,
        hashtags=[str(t) for t in options.get("hashtags") or []],
        topic=options.get("topic") or None,
        **content_builder.extras_for(thread, dict(enumerate(images))),
    )
    verdicts = await post_check.check_platforms(
        db, content, changes.platforms, require_credentials=True, scratch_prefix="preview-check"
    )
    refused = [f"{name}: {v['error']}" for name, v in verdicts.items() if not v["ok"]]
    if refused:
        raise EditRejected("Not saved, because not every platform would take it. " + " ".join(refused))


def _apply(post: ScheduledPost, changes: Changes, new_paths: list[str]) -> list[str]:
    """Write ``changes`` onto a locked post. Returns the uploads it let go of."""
    post.platforms = changes.platforms
    post.recurrence = changes.recurrence
    post.custom_headline = changes.custom_headline
    if post.content_type in TYPED_TYPES:
        post.custom_text = changes.custom_text
    if post.content_type in ("quote", "quote_image"):
        post.quote_id = changes.quote_id
        if changes.cooldown_days is not None:
            post.cooldown_days = changes.cooldown_days
        if post.recurrence and post.source == "manual":
            post.source = "recurring_quote"

    options = dict(post.options or {})
    released: list[str] = []
    if post.content_type in PHOTO_TYPES:
        before = list(options.get("image_paths") or [])
        after = [before[i] for i in changes.kept_images] + new_paths
        if after != before:
            # Positions moved, so every copy made so far names the wrong photo.
            discard([str(p) for p in _copies_of(post.id, len(before))])
            if post.generated_image_path:
                post.generated_image_path = None
        released = [p for p in before if p not in after]
        if after:
            options["image_paths"] = after
        else:
            options.pop("image_paths", None)
    for key in changes.option_removals:
        options.pop(key, None)
    options.update(changes.option_updates)
    post.options = options or None
    return released


# --- Duplicating ------------------------------------------------------------


def _copy_upload(raw: str) -> str | None:
    """A fresh copy of one of a post's photos, or None if it is gone."""
    source = Path(raw)
    if not source.is_file():
        return None
    target = settings.uploads_dir / f"{uuid.uuid4().hex}{source.suffix.lower()}"
    shutil.copyfile(source, target)
    return str(target)


@router.post("/posts/{post_id}/duplicate")
async def save_duplicate(
    post_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    original = await _load(db, post_id)
    if original is None:
        return see_other("/posts", error=f"Post #{post_id} does not exist.")

    settings.ensure_media_dirs()
    made: list[str] = []
    uploaded: list[str] = []
    try:
        changes = read_changes(form, original, curator=False)
        await _check_quote(db, changes.quote_id)

        options = {
            k: v
            for k, v in (original.options or {}).items()
            # The copy is the operator's own post, not the Automation page's.
            if k != automation_service.AUTOMATION_FLAG
        }
        paths = list(options.pop("image_paths", None) or [])
        if original.content_type == "custom_card":
            copied = _copy_upload(paths[0]) if paths else None
            if copied is None:
                raise EditRejected(
                    "This card's photo is no longer on disk (it is deleted once a "
                    "post has gone out), so it cannot be copied. Make a new card "
                    "in Compose."
                )
            made.append(copied)
        else:
            for index in changes.kept_images:
                copied = _copy_upload(paths[index])
                if copied is None:
                    raise EditRejected(
                        "One of the photos you kept is no longer on disk. Untick "
                        "it, or attach it again."
                    )
                made.append(copied)
            uploaded = await _save_uploads(form.getlist("images"))
            made += uploaded
        _require_content(original, changes, len(made))
    except (EditRejected, UploadRejected) as exc:
        discard(made)
        return see_other(f"/posts/{post_id}/duplicate", error=str(exc))

    copy = ScheduledPost(
        source="recurring_quote"
        if changes.recurrence and original.content_type in ("quote", "quote_image")
        else "manual",
        content_type=original.content_type,
        quote_id=changes.quote_id if original.content_type in ("quote", "quote_image") else None,
        custom_text=changes.custom_text
        if original.content_type in TYPED_TYPES
        else original.custom_text,
        custom_headline=changes.custom_headline,
        platforms=changes.platforms,
        scheduled_time=changes.scheduled_time,
        recurrence=changes.recurrence,
        cooldown_days=changes.cooldown_days
        if changes.cooldown_days is not None
        else original.cooldown_days,
        max_retries=original.max_retries,
        status="pending",
    )
    for key in changes.option_removals:
        options.pop(key, None)
    options.update(changes.option_updates)
    if made:
        options["image_paths"] = made
    copy.options = options or None
    db.add(copy)
    await db.commit()
    await db.refresh(copy)

    scheduler_service.register(copy.id, copy.scheduled_time)
    logger.info("Post %s duplicated as post %s", post_id, copy.id)
    message = f"Post #{copy.id} scheduled, a copy of #{post_id}."
    if uploaded and form.get("keep_in_library") == "on":
        message += " " + await _keep_in_library(db, uploaded, form)
    return see_other("/posts", message=message)


# --- Checking what each platform would get ----------------------------------


@router.post("/api/posts/{post_id}/check")
async def check_post(
    post_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """The text each ticked platform would receive, and whether it would take it.

    Built from the form as it stands, unsaved, through the same shaping and
    validation a send uses. A quote's words are chosen when it fires, so a
    quote post can only be checked for its platforms, not its text.
    """
    form = await request.form()
    post = await _load(db, post_id)
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)
    if post.content_type not in TYPED_TYPES:
        return JSONResponse(
            {"error": "A quote is picked when the post goes out, so there is no text to check yet."},
            status_code=400,
        )

    platforms = _collect_platforms(form)
    if not platforms:
        return JSONResponse({"error": "Select at least one platform."}, status_code=400)

    curator = is_curator_post(post)
    existing = list((post.options or {}).get("image_paths") or [])
    images: list[Path] = []
    if post.content_type == "custom_card":
        images = [Path(p) for p in existing[:1]]
    elif curator:
        # Its photos and link are fixed, so they are not on the form.
        images = [Path(p) for p in existing]
    else:
        for raw in form.getlist("keep_images"):
            index = _optional_int(str(raw))
            if index is not None and 0 <= index < len(existing):
                images.append(Path(existing[index]))

    scratch: list[str] = []
    try:
        settings.ensure_media_dirs()
        for upload in [] if curator else form.getlist("images"):
            if upload and getattr(upload, "filename", ""):
                saved = await save_upload(
                    upload,
                    directory=settings.uploads_dir / "previews",
                    allowed_types=ALLOWED_IMAGE_TYPES,
                    max_bytes=settings.max_upload_mb * 1024 * 1024,
                )
                scratch.append(str(saved))
                images.append(saved)
        images = [p for p in images if p.is_file()]

        options = post.options or {}
        thread = None
        if not curator and post.content_type == "custom_text" and len(_kept_parts(form)) < 2:
            try:
                thread = thread_marks.thread_from_text(
                    str(form.get("custom_text") or ""), numbered=form.get("thread_numbered") == "on"
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            problem = thread_marks.photo_problem(thread, len(images)) if thread else None
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
        if len(_kept_parts(form)) >= 2:
            try:
                thread = read_thread(form)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            if curator:
                _keep_part_photos(post, thread)
            else:
                place_photos(form, thread, len(images))
        thread = thread_options({"thread": thread}) if thread else None
        text = "\n\n".join(thread["parts"]) if thread else str(form.get("custom_text") or "").strip()
        parts = thread["parts"] if thread else []
        auto = form.get("auto_thread") == "on" or (curator and options.get("auto_thread"))
        if not parts and auto and text:
            parts = [text]
        own_tags = (
            read_post_hashtags(form)
            if post.content_type in TAGGED_TYPES and not curator
            else [str(t) for t in options.get("hashtags") or []]
        )
        content = PostContent(
            text=text,
            thread=parts,
            thread_numbered=bool(thread["numbered"]) if thread else bool(options.get("thread_numbered")),
            thread_link_last=options.get("thread_link") == "last",
            headline=str(form.get("custom_headline") or "").strip() or None,
            image_paths=images,
            image_alt=str(form.get("image_alt") or "").strip() or None,
            **content_builder.extras_for(thread, dict(enumerate(images))),
            link=(options.get("link") if curator else str(form.get("link") or "").strip() or None)
            if post.content_type == "news_link"
            else None,
            links=_check_links(post, form, options, curator),
            hashtags=own_tags,
            topic=options.get("topic") or None,
        )
        verdicts = await post_check.check_platforms(
            db,
            content,
            platforms,
            # A curator post's save refuses a platform with no credentials, so
            # its check must say so too.
            require_credentials=curator,
            scratch_prefix="preview-check",
            include_text=True,
        )
    except UploadRejected as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    finally:
        discard(scratch)
    return JSONResponse({"ok": all(v["ok"] for v in verdicts.values()), "platforms": verdicts})


# --- Bulk actions and removal ------------------------------------------------


async def _cancel_one(db: AsyncSession, post: ScheduledPost) -> None:
    leftovers = posting_service.image_post_files(post)
    post.status = "cancelled"
    await db.commit()
    scheduler_service.unregister(post.id)
    discard([str(path) for path in leftovers])


@router.post("/api/posts/bulk")
async def bulk_action(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Cancel or move several pending posts at once.

    The quote schedule's own post is left alone: cancelling it turns the
    schedule off and moving it fights the Automation page, and neither should
    happen as a side effect of ticking a box. Each post is handled on its own,
    so one that went out in the meantime does not stop the rest.
    """
    form = await request.form()
    action = str(form.get("action") or "")
    ids = [i for i in (_optional_int(str(v)) for v in form.getlist("ids")) if i is not None]
    if not ids:
        return JSONResponse({"error": "Tick at least one post."}, status_code=400)
    if action not in ("cancel", "shift"):
        return JSONResponse({"error": "Unknown action."}, status_code=400)

    shift = timedelta(0)
    days = 0
    if action == "shift":
        try:
            amount = int(str(form.get("amount") or ""))
        except ValueError:
            return JSONResponse({"error": "Enter how far to move them."}, status_code=400)
        unit = str(form.get("unit") or "minutes")
        if unit not in ("minutes", "hours", "days"):
            return JSONResponse({"error": "Unknown unit."}, status_code=400)
        if abs(amount) > MAX_SHIFT[unit]:
            # A move this size was a typo; unbounded, it overflowed datetime.
            return JSONResponse(
                {"error": f"Move them by at most {MAX_SHIFT[unit]:,} {unit}."}, status_code=400
            )
        # Days are calendar days, so 9am stays 9am across a clock change;
        # minutes and hours are elapsed time.
        days = amount if unit == "days" else 0
        shift = timedelta(0) if days else timedelta(**{unit: amount})
        if not shift and not days:
            return JSONResponse({"error": "Enter how far to move them."}, status_code=400)

    done: list[int] = []
    skipped: dict[int, str] = {}
    for post_id in dict.fromkeys(ids):
        await db.rollback()
        post = (
            await db.execute(
                select(ScheduledPost)
                .where(ScheduledPost.id == post_id)
                .options(lazyload("*"))
                .with_for_update(of=ScheduledPost)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if post is None:
            skipped[post_id] = "does not exist"
            continue
        if post.status != "pending":
            skipped[post_id] = f"is {post.status}"
            await db.rollback()
            continue
        if is_automation_head(post):
            skipped[post_id] = "is the quote schedule's; change it on the Automation page"
            await db.rollback()
            continue

        if action == "cancel":
            await _cancel_one(db, post)
        else:
            when = (
                calendar_service.shift_local_days(post.scheduled_time, days)
                if days
                else post.scheduled_time + shift
            )
            if when < utcnow() - PAST_TOLERANCE:
                skipped[post_id] = "would move into the past"
                await db.rollback()
                continue
            post.scheduled_time = when
            await db.commit()
            scheduler_service.register(post_id, when)
        done.append(post_id)

    logger.info("Bulk %s: %s done, %s skipped", action, done, skipped)
    return JSONResponse({"ok": True, "done": done, "skipped": skipped})


@router.post("/api/posts/{post_id}/finish-thread")
async def finish_thread(
    post_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Post the rest of a thread that stopped part-way on one platform."""
    form = await request.form()
    platform = str(form.get("platform") or "")
    if platform not in registry.ADAPTERS:
        return JSONResponse({"error": "Unknown platform."}, status_code=400)
    progress = await posting_service.finish_thread(db, post_id, platform)
    if progress is None:
        return JSONResponse({"error": "That thread has nothing left to send."}, status_code=409)
    return JSONResponse(
        {
            "ok": not posting_service.thread_incomplete(progress),
            "note": posting_service.thread_note(progress),
        }
    )


@router.post("/api/posts/{post_id}/delete")
async def delete_post(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Remove a cancelled post for good.

    Only a cancelled one, and only if nothing of it was ever published: a
    post's delivery log goes with it, and that log is what stops a retry
    double-posting -- for anything that reached a platform it must stay. A
    curator post stays too, because the curator asks after it by id.
    """
    post = await db.get(ScheduledPost, post_id)
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)
    if post.status != "cancelled":
        return JSONResponse(
            {"error": f"Post is {post.status}; only a cancelled post can be removed."},
            status_code=400,
        )
    if is_curator_post(post):
        return JSONResponse(
            {"error": "The news curator still tracks this post, so it stays."},
            status_code=400,
        )
    sent = await db.scalar(
        select(PostLog.id).where(PostLog.post_id == post_id, PostLog.status == "success").limit(1)
    )
    if sent is not None:
        return JSONResponse(
            {"error": "Part of this post was published, so its record stays."},
            status_code=400,
        )

    leftovers = posting_service.image_post_files(post)
    await db.delete(post)
    await db.commit()
    scheduler_service.unregister(post_id)
    discard([str(path) for path in leftovers])
    logger.info("Post %s removed", post_id)
    return JSONResponse({"ok": True})
