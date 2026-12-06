"""Composing, scheduling, cancelling and retrying posts.

Every mutation keeps the scheduler in step: creating or rescheduling a post
registers its one-shot job, cancelling removes it. The database stays the
source of truth, so a restart rebuilds the same job set.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import uuid
import weakref
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from hub.core import threads as thread_marks
from hub.core import tones as summary_tones
from hub.posting import card_form, form_values
from hub.posting.config import settings
from hub.posting.database import get_db
from hub.posting.models import (
    Author,
    AuthorImage,
    PostTest,
    Quote,
    QuoteSchedule,
    ScheduledPost,
)
from hub.posting.redirects import see_other
from hub.posting.security import require_login
from hub.posting.services import (
    ab_wording,
    article_text,
    automation_service,
    content_builder,
    image_service,
    library,
    ollama,
    posting_service,
    quote_service,
    settings_service,
    summary,
)
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PlatformError, PostContent
from hub.posting.services.recurrence import is_valid_recurrence, next_occurrence
from hub.posting.services.scheduler_service import SERIES_HANDED_ON, scheduler_service
from hub.posting.templating import templates
from hub.posting.timeutils import (
    format_local,
    format_local_input,
    parse_local_input,
    utcnow,
)
from hub.posting.uploads import UploadRejected, discard, save_upload

logger = logging.getLogger(__name__)
router = APIRouter(tags=["posts"])

#: ``scheduled_posts.custom_headline`` is String(280); Reddit's own cap is 300.
MAX_HEADLINE = 280
#: Ten years: the Automation page's own ceiling for a cooldown.
MAX_COOLDOWN_DAYS = 3650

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

CONTENT_TYPES = (
    "custom_text",
    "quote",
    "quote_image",
    "news_link",
    "video",
    "image",
    "custom_card",
)

#: A preview's photo is kept under this token in uploads/previews. Anything that
#: is not exactly 32 lowercase hex characters never reaches a path.
_PREVIEW_TOKEN = re.compile(r"^[0-9a-f]{32}$")

#: One preview render at a time per event loop. Typing in the Compose form fires
#: a render per pause; on a droplet with one CPU they would otherwise pile up
#: behind each other and behind real sends. Per loop for the same reason as
#: posting_service._send_lock.
_render_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _render_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _render_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _render_locks[loop] = lock
    return lock


def _previews_dir() -> Path:
    return settings.uploads_dir / "previews"


def _preview_source(token: str) -> Path | None:
    """The scratch photo behind a preview token, or None."""
    token = (token or "").strip()
    if not _PREVIEW_TOKEN.match(token):
        return None
    for candidate in _previews_dir().glob(f"{token}.*"):
        if candidate.is_file():
            return candidate
    return None


async def _card_options(db: AsyncSession, form) -> dict:
    """The custom card's options as submitted, validated and resolved.

    Raises ValueError with a message meant for the form. The colours are
    resolved to hex *now*, from the chosen theme or preset, and stored with the
    post: a later change in Settings must not restyle a card already scheduled.
    """
    palette = str(form.get("card_palette") or "theme")
    theme = await settings_service.get_card_theme(db)
    shadow, highlight = theme.shadow_hex, theme.highlight_hex
    if palette.startswith("preset:"):
        wanted = palette[len("preset:") :]
        match = next(
            (p for p in await settings_service.list_card_presets(db) if p.name == wanted),
            None,
        )
        if match is None:
            raise ValueError("That colour preset no longer exists.")
        shadow, highlight = match.shadow_hex, match.highlight_hex

    options = image_service.normalise_card_options(
        {
            **card_form.raw_style_from_form(form),
            "text": form.get("card_text"),
            "attribution": form.get("card_attribution"),
            "layout": form.get("card_layout") or image_service.DEFAULT_CARD_LAYOUT,
            "shape": form.get("card_shape"),
            "duotone": form.get("card_duotone") == "on",
            "shadow": shadow,
            "highlight": highlight,
            "add_hashtags": form.get("card_hashtags") == "on",
        },
        strict=True,
    )
    # The gradient is resolved now too, for the same reason as the colours.
    for key, value in theme.style_defaults().items():
        if options[key] is None:
            options[key] = value
    return options


async def _render_card(source: Path, options: dict, output: Path) -> image_service.CardRender:
    async with _render_lock():
        return await asyncio.to_thread(
            image_service.render_custom_card_sync, source, options, output
        )


@router.post("/api/compose/summarise")
async def compose_summarise(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """A briefing of the article at ``url`` in ``tone``, written by Ollama on the
    operator's PC. Nothing is saved: the page puts it in the message box."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "That request could not be read."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "That request could not be read."}, status_code=400)
    try:
        result = await summary.summarise(
            db, str(body.get("url") or "")[:2048], str(body.get("tone") or "") or None,
            model=str(body.get("model") or "") or None,
        )
    except article_text.ArticleUnreadable as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except ollama.OllamaUnavailable as exc:
        return JSONResponse({"error": str(exc)}, status_code=503)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"text": result.text, "model": result.model, "tone": result.tone,
            "tone_label": summary_tones.label(result.tone), "outlet": result.outlet, "url": result.url}


@router.post("/api/compose/card-preview")
async def card_preview(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Render a custom card exactly as it would be posted, without posting it.

    The first call carries the photo; it is kept under a random token so the
    tweaks that follow send the token instead of the file. Same renderer, same
    options and same source as the send, so the preview is the post. Nothing is
    written to the database.
    """
    form = await request.form()
    try:
        options = await _card_options(db, form)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    settings.ensure_media_dirs()
    source: Path | None = None
    upload = next((u for u in form.getlist("images") if u and getattr(u, "filename", "")), None)
    if upload is not None:
        try:
            source = await save_upload(
                upload,
                directory=_previews_dir(),
                allowed_types=ALLOWED_IMAGE_TYPES,
                max_bytes=settings.max_upload_mb * 1024 * 1024,
            )
        except UploadRejected as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    else:
        source = _preview_source(str(form.get("preview_token") or ""))
        if source is None:
            return JSONResponse(
                {"error": "Choose the photo first (or choose it again)."}, status_code=400
            )

    token = source.stem
    output = settings.generated_dir / f"preview-{token}.jpg"
    try:
        render = await _render_card(source, options, output)
    except image_service.ImageRenderError as exc:
        return JSONResponse({"error": str(exc), "token": token}, status_code=422)

    return JSONResponse(
        {
            "ok": True,
            "token": token,
            # Cache-bust: the same file name is rewritten on every tweak.
            "url": f"/media/generated/{output.name}?v={uuid.uuid4().hex[:8]}",
            "fits": render.fits,
            "warning": None
            if render.fits
            else "The quote is too long to fit; shorten it or use the portrait shape.",
        }
    )



async def _preview_quote(db: AsyncSession, form) -> Quote | None:
    """The quote a card preview is drawn with: the one asked for, or any
    active quote (by the chosen author, if any). Nothing is marked used."""
    query = (
        select(Quote)
        .join(Author, Quote.author_id == Author.id)
        .options(joinedload(Quote.author))
        .where(Quote.status == "active")
    )
    quote_id = _optional_int(form.get("quote_id"))
    if quote_id is not None:
        query = query.where(Quote.id == quote_id)
    else:
        # One author (Compose), or a schedule's authors and fields.
        getlist = getattr(form, "getlist", lambda _key: [])
        pool = quote_service.QuotePool(
            author_id=_optional_int(form.get("author_id")),
            author_ids=tuple(
                n for a in getlist("author_ids") if (n := form_values.digits(a)) is not None
            ),
            author_fields=tuple(str(f) for f in getlist("author_fields") if f),
        )
        query = query.where(*pool.conditions()).order_by(func.random()).limit(1)
    return (await db.execute(query)).unique().scalars().first()


@router.post("/api/cards/quote-preview")
async def quote_card_preview(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Draw a database quote card in the style being edited, without posting.

    Used by Compose and the Automation page. The quote is picked once and its
    id handed back, so the tweaks that follow redraw the same quote rather
    than a new one each time. ``image_id`` draws a particular author photo,
    which is how the Authors page previews a photo's crop position.
    """
    form = await request.form()
    try:
        style = card_form.style_from_form(form)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    author_image: AuthorImage | None = None
    image_id = _optional_int(form.get("image_id"))
    if image_id is not None:
        author_image = await db.get(AuthorImage, image_id)
        if author_image is None:
            return JSONResponse({"error": "No such photo."}, status_code=404)
        form_author = author_image.author_id
        quote = await _preview_quote(db, {"author_id": str(form_author)})
        if quote is None:
            quote = await _preview_quote(db, {})
    else:
        quote = await _preview_quote(db, form)
    if quote is None:
        return JSONResponse(
            {"error": "There are no active quotes to preview with."}, status_code=404
        )

    try:
        async with _render_lock():
            card = await image_service.render_quote_card(
                db,
                quote=quote,
                preset=image_service.normalise_preset(form.get("image_preset")),
                force=True,
                style=style,
                author_image=author_image,
            )
    except image_service.ImageRenderError as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)

    return JSONResponse(
        {
            "ok": True,
            "url": f"{card.url}?v={uuid.uuid4().hex[:8]}",
            "quote_id": quote.id,
            "quote": quote.text,
            "author": quote.author.name if quote.author else None,
            "photo": card.background_used,
        }
    )


def _optional_int(raw: str | None) -> int | None:
    """A form field that is either blank or a number. None means neither."""
    return form_values.digits(raw)


def curator_prefill(
    text: str | None, link: str | None, words: str | None, credit: str | None, open_tool: str | None
) -> dict:
    """What the news curator's "make a meme / quote card" button hands over.

    The curator lives on another machine and cannot reach this one, so its
    button just opens Compose with the story in the address. Everything is
    bounded and only a web address is kept as the link: it all ends up in
    form fields and a script, and an address can be written by anyone.
    """
    address = (link or "").strip()[:2048]
    if urlsplit(address).scheme not in ("http", "https") or not urlsplit(address).hostname:
        address = ""
    return {
        "text": (text or "").strip()[:3000],
        "link": address,
        "words": (words or "").strip()[:600],
        "credit": (credit or "").strip()[:120],
        "open": open_tool if open_tool in ("meme", "card") else "",
    }


@router.get("/compose", response_class=HTMLResponse)
async def compose_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    error: str | None = None,
    created: int | None = None,
    at: str | None = None,
    text: str | None = None,
    link: str | None = None,
    words: str | None = None,
    credit: str | None = None,
    tool: str | None = Query(None, alias="open"),
    back: str | None = Query(None, alias="return"),
    _user: str = Depends(require_login),
):
    prefill = curator_prefill(text, link, words, credit, tool)
    # "?at=" from the calendar's empty days. Shown only if it reads as a time.
    try:
        prefill_time = format_local_input(parse_local_input(at)) if at else ""
    except ValueError:
        prefill_time = ""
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
            "ab_kinds": _ab_kinds(),
            "ab_styles": {k: v[0] for k, v in ab_wording.STYLES.items()},
            "ollama_on": ollama.configured(),
            "tone_groups": summary_tones.GROUPS,
            "default_tone": summary_tones.DEFAULT_TONE,
            "platforms": platform_cards,
            "authors": authors,
            "error": error,
            "created": created,
            "default_cooldown": await settings_service.default_cooldown_days(db),
            "card_theme": await settings_service.get_card_theme(db),
            "card_presets": await settings_service.list_card_presets(db),
            "card_style": image_service.DEFAULT_CARD_STYLE,
            "max_upload_mb": settings.max_upload_mb,
            "max_post_images": MAX_POST_IMAGES,
            "prefill_time": prefill_time,
            "prefill": prefill,
            # Opened by the curator's draft page as a popup: the finished picture goes
            # back to it. Only ever to this site's own origin (compose.html), so a link
            # cannot name where a picture is sent.
            "back_to_curator": back == "1",
            "thread_limits": thread_limits(),
            "hashtag_platforms": hashtag_platforms(),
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


def _upload_names(form) -> list[str]:
    """The picked files' names, in the order _save_uploads stores them."""
    return [u.filename for u in form.getlist("images") if u and getattr(u, "filename", "")]


async def _keep_in_library(db: AsyncSession, paths: list[str], form, names: list[str] | None = None) -> str:
    """Keep a post's photos in the library ("Keep in the library" ticked) and
    say how it went, for the page the operator lands on."""
    names = names if names is not None else _upload_names(form)
    items = [
        (Path(path), library.name_from_filename(names[i] if i < len(names) else None))
        for i, path in enumerate(paths)
    ]
    added, problems = await library.keep_quietly(db, items)
    already = len(items) - added - len(problems)
    parts = []
    if added:
        parts.append(f"{added} photo{'' if added == 1 else 's'} kept in the library")
    if already:
        parts.append(f"{already} already in the library" if added else
                     ("Already in the library" if already == 1 else f"All {already} already in the library"))
    note = ", ".join(parts) + "." if parts else ""
    if problems:
        note = (note + " " + " ".join(problems)).strip()
    return note


#: Types whose own hashtags the operator types on Compose and the edit page.
TAGGED_TYPES = ("custom_text", "image", "custom_card")
#: More than this on one post reads as spam on every platform that takes them.
MAX_POST_HASHTAGS = 15


MAX_POST_LINKS = 10


def _shaping_notes(
    text: str, thread: dict | None, options: dict, platforms: dict, image_paths: list[str]
) -> tuple[list[str], list[str]]:
    """What each platform would refuse, and what it would quietly leave off."""
    from hub.posting.services.content_builder import (
        extras_for,
        post_links,
        sendable_path,
        thread_options,
    )

    parts = thread["parts"] if thread else ([text] if options.get("auto_thread") and text else [])
    links = post_links(options)
    sendable = [sendable_path(Path(p)) for p in image_paths]
    content = PostContent(
        text=text,
        thread=parts,
        thread_numbered=bool(thread and thread["numbered"]),
        link=links[0] if links else None,
        links=links,
        hashtags=[str(t) for t in options.get("hashtags") or []],
        image_paths=sendable,
        **extras_for(thread_options({"thread": thread}) if thread else None, dict(enumerate(sendable))),
    )
    problems: list[str] = []
    notes: list[str] = []
    for name, platform_options in platforms.items():
        cls = registry.ADAPTERS.get(name)
        if cls is None:
            continue
        try:
            shaped = posting_service.shape_for_platform(content, cls({}), platform_options)
        except PlatformError as exc:
            problems.append(exc.message)
            continue
        notes += shaped.warnings
    return problems, notes


def read_links(form) -> list[str]:
    """The Links box: one http(s) address per line. Raises ValueError for the form."""
    links: list[str] = []
    for line in str(form.get("links") or "").splitlines():
        link = line.strip()
        if not link:
            continue
        parts = urlsplit(link)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"{link[:80]} is not an http(s) address.")
        if link not in links:
            links.append(link[:2048])
    if len(links) > MAX_POST_LINKS:
        raise ValueError(f"A post takes at most {MAX_POST_LINKS} links.")
    return links


def read_post_hashtags(form) -> list[str]:
    """The post's own hashtags, as typed: spaces or commas, ``#`` optional."""
    return settings_service.parse_hashtag_list(str(form.get("hashtags") or ""))[:MAX_POST_HASHTAGS]


def hashtag_platforms() -> list[str]:
    """Who takes hashtags, for the help text -- from the adapters, not a list."""
    return [cls.display_name for cls in registry.ADAPTERS.values() if cls.uses_hashtags]


#: Posts in one thread. Bluesky alone would need 18 for a 5,000-character text.
MAX_THREAD_PARTS = 25


def _kept_parts(form) -> list[int]:
    """The positions of the thread boxes that have words in them: a blank box
    is dropped, and everything placed on it goes to the first post."""
    return [i for i, part in enumerate(form.getlist("thread_part")) if str(part).strip()]


def read_thread(form) -> dict:
    """The thread boxes of a submitted form. Raises ValueError for the form.

    Each box can carry its own hashtags (``thread_tags``) and Threads topic
    (``thread_topic``), parallel to ``thread_part``; they are kept as ``meta``,
    which is left out altogether when no box uses it.
    """
    parts_raw = form.getlist("thread_part")
    kept = _kept_parts(form)
    parts = [str(parts_raw[i]).strip() for i in kept]
    if len(parts) < 2:
        raise ValueError("A thread needs at least two posts. For one, choose Custom text.")
    if len(parts) > MAX_THREAD_PARTS:
        raise ValueError(f"A thread takes at most {MAX_THREAD_PARTS} posts.")
    tags_raw, topics_raw = form.getlist("thread_tags"), form.getlist("thread_topic")
    meta: list[dict] = []
    for number, i in enumerate(kept, start=1):
        entry: dict = {}
        tags = settings_service.parse_hashtag_list(str(tags_raw[i]) if i < len(tags_raw) else "")
        if tags:
            entry["hashtags"] = tags[:MAX_POST_HASHTAGS]
        topic = " ".join(str(topics_raw[i]).split()) if i < len(topics_raw) else ""
        if topic:
            if len(topic) > content_builder.MAX_PART_TOPIC:
                raise ValueError(f"Post {number}: a Threads topic is at most {content_builder.MAX_PART_TOPIC} characters.")
            if any(c in topic for c in content_builder.TOPIC_FORBIDDEN):
                raise ValueError(f"Post {number}: a Threads topic cannot contain #, a period or &.")
            entry["topic"] = topic
        meta.append(entry)
    thread: dict = {"parts": parts, "numbered": form.get("thread_numbered") == "on"}
    if any(meta):
        thread["meta"] = meta
    return thread


def place_photos(form, thread: dict, count: int, *, first: int = 0) -> None:
    """Put the form's photos on the thread's posts, from ``photo_post``.

    ``photo_post`` is one value per photo, in the order the photos are saved:
    the number of the post it goes on, as the boxes were numbered when the form
    was sent. A photo with no number, or one for a box that was blank, goes on
    the first post. Nothing is stored unless some photo is on a later post --
    all on the first is how a thread has always sent them. ``first`` is the
    position of the form's first photo among the post's photos, for the edit
    page, where photos already on the post come before the new ones.
    """
    kept = _kept_parts(form)
    index_of = {raw: new for new, raw in enumerate(kept)}
    chosen = form.getlist("photo_post")
    meta = [dict(m) for m in (thread.get("meta") or [{} for _ in thread["parts"]])]
    placed = False
    for k in range(count):
        try:
            target = index_of.get(int(chosen[k]) - 1) if k < len(chosen) else None
        except (TypeError, ValueError):
            target = None
        if target:
            meta[target].setdefault("images", []).append(first + k)
            placed = True
    if placed:
        thread["meta"] = meta


def thread_limits() -> dict[str, dict]:
    """The platforms that post threads, with their limits, for the editor."""
    return {
        name: {
            "name": cls.display_name,
            "limit": cls.max_text_length,
            "hashtags": cls.uses_hashtags,
            "topic": cls.topic_option is not None,
        }
        for name, cls in registry.ADAPTERS.items()
        if getattr(cls, "supports_threads", False) and cls.max_text_length
    }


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

    # A thread is a custom-text post that carries its parts; see thread_options.
    thread: dict | None = None
    if content_type == "thread":
        try:
            thread = read_thread(form)
        except ValueError as exc:
            return fail(str(exc))
        content_type = "custom_text"

    if recurrence and not is_valid_recurrence(recurrence):
        return fail(f"{recurrence!r} is not a valid cron expression or pattern.")

    if content_type not in CONTENT_TYPES:
        return fail(f"{content_type!r} is not a kind of post.")

    if content_type in ("image", "custom_card") and recurrence:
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

    if content_type == "custom_card" and not image_paths:
        # The photo was chosen for the preview and is waiting under its token.
        scratch = _preview_source(str(form.get("preview_token") or ""))
        if scratch is None:
            return fail("Choose the photo for the card.")
        moved = settings.uploads_dir / scratch.name
        shutil.move(str(scratch), str(moved))
        image_paths.append(str(moved))

    card_options: dict | None = None
    if content_type == "custom_card":
        if len(image_paths) != 1:
            return fail("A quote card takes exactly one photo.")
        try:
            card_options = await _card_options(db, form)
        except ValueError as exc:
            return fail(str(exc))
        # Draw it once now: a card that cannot be drawn is refused here, not
        # found out when it is due to go out.
        check = settings.generated_dir / f"preview-check-{uuid.uuid4().hex}.jpg"
        try:
            render = await _render_card(Path(image_paths[0]), card_options, check)
        except image_service.ImageRenderError as exc:
            return fail(str(exc))
        finally:
            check.unlink(missing_ok=True)
        if not render.fits:
            return fail("The quote is too long to fit on the card. Shorten it or use the portrait shape.")

    options: dict = {}
    if image_paths:
        options["image_paths"] = image_paths
    if card_options is not None:
        options["card"] = card_options
    image_alt = (form.get("image_alt") or "").strip()
    if image_alt and image_paths and content_type in ("image", "custom_text"):
        options["image_alt"] = image_alt[:1000]

    custom_text = (form.get("custom_text") or "").strip() or None
    # "---" lines in the message box make a thread, as in the curator's drafts.
    marked = False
    if thread is None and content_type == "custom_text" and custom_text:
        try:
            thread = thread_marks.thread_from_text(custom_text, numbered=form.get("thread_numbered") == "on")
        except ValueError as exc:
            return fail(str(exc))
        if thread is not None:
            marked = True
            problem = thread_marks.photo_problem(thread, len(image_paths))
            if problem:
                return fail(problem)
        else:
            problem = thread_marks.stray_message(custom_text)
            if problem:
                return fail(problem)
    if thread is not None:
        if not marked:
            place_photos(form, thread, len(image_paths))
        # What a platform without threads gets, and what lists and the
        # calendar show.
        custom_text = "\n\n".join(thread["parts"])
        options["thread"] = thread
    if content_type in TAGGED_TYPES:
        tags = read_post_hashtags(form)
        if tags:
            options["hashtags"] = tags
    if content_type == "custom_text" and thread is None and form.get("auto_thread") == "on":
        options["auto_thread"] = True
    if content_type == "custom_text" and form.get("summary_tone") in summary_tones.TONES:
        # Set by "Summarise this link" only when the model wrote the message, so the
        # metrics app can compare tones (the curator's summaries carry it too).
        options["summary_tone"] = form.get("summary_tone")
    if content_type == "custom_text":
        try:
            links = read_links(form)
        except ValueError as exc:
            return fail(str(exc))
        if links:
            options["links"] = links
    headline = (form.get("custom_headline") or "").strip() or None
    quote_id = None
    source = "manual"

    if content_type in ("quote", "quote_image"):
        source = "recurring_quote" if recurrence else "manual"
        options["image_preset"] = form.get("image_preset") or "square"
        if content_type == "quote_image":
            try:
                options["card_style"] = card_form.style_from_form(form)
            except ValueError as exc:
                return fail(str(exc))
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

    # Checked here, before the insert: each used to reach MySQL and come back
    # as a 500 after the photos were saved, leaving them with nothing pointing
    # at them. Same rules as the edit page.
    if quote_id is not None and await db.get(Quote, quote_id) is None:
        return fail(f"Quote #{quote_id} no longer exists. Pick another.")
    if headline and len(headline) > MAX_HEADLINE:
        return fail(f"The title is longer than {MAX_HEADLINE} characters.")

    send_notes: list[str] = []
    if content_type == "custom_text":
        # Shaped now as it will be sent, so a link Threads will not take is
        # refused here and hashtags that will be left off are said, rather
        # than either being found out when the post goes.
        problems, send_notes = _shaping_notes(custom_text or "", thread, options, platforms, image_paths)
        if problems:
            return fail(" ".join(problems))

    fallback_cooldown = await settings_service.default_cooldown_days(db)
    cooldown_raw = (form.get("cooldown_days") or "").strip()
    typed = form_values.digits(cooldown_raw)
    cooldown_days = fallback_cooldown if typed is None else min(typed, MAX_COOLDOWN_DAYS)

    if form.get("ab_test") == "on":
        if recurrence:
            return fail("An A/B test goes out once; it cannot repeat on a schedule.")
        if content_type != "custom_text":
            return fail("Make A/B test takes an ordinary post or a thread, not a quote.")
        if len(platforms) != 1:
            return fail("An A/B test goes to one platform, so both versions reach the same followers. Tick just one.")
        return await _create_ab_test(
            db, form, platforms=platforms, custom_text=custom_text, headline=headline,
            options=options, image_paths=image_paths, scheduled_time=scheduled_time,
            cooldown_days=cooldown_days, fail=fail,
        )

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
    try:
        await db.commit()
    except Exception:
        # Whatever the database refused, the photos saved for it are orphans.
        discard(image_paths)
        raise
    await db.refresh(post)

    # After the post is saved, and never able to fail it.
    library_note = None
    if image_paths and form.get("keep_in_library") == "on":
        library_note = await _keep_in_library(db, image_paths, form)

    if post_now:
        # Run it inline so the operator sees the result immediately rather
        # than watching a row sit at "pending" -- through the scheduler's own
        # path, so a retry gets its job and a repeating post moves on to its
        # next run only once this one is finished.
        claimed = await scheduler_service.claim(db, post.id)
        if claimed is not None:
            await scheduler_service.run_claimed(db, claimed, force_dry_run=force_dry_run)
    else:
        scheduler_service.register(post.id, post.scheduled_time)

    return see_other("/", created=post.id, library=library_note, note=" ".join(send_notes) or None)


def _ab_kinds() -> dict[str, str]:
    """What Make A/B test can change, with the labels the tests use."""
    from hub.posting.services import ab_tests, ab_variants

    return {k: ab_tests.CHANGE_KINDS[k] for k in ab_variants.BUTTON_KINDS}


async def _create_ab_test(db, form, *, platforms, custom_text, headline, options, image_paths,
                          scheduled_time, cooldown_days, fail):
    """Schedule the composed post (B) and the same post without the thing tested (A),
    a few hours apart on one platform, and file both into a new test.

    Which goes first alternates from test to test, so the second slot's handicap
    (followers who just saw the first) falls on A and B equally over time.
    """
    from hub.posting.routes.post_edit import _copy_upload
    from hub.posting.services import ab_tests, ab_variants

    (platform, platform_options), = platforms.items()
    kind = str(form.get("ab_change") or "")
    gap = form_values.digits(form.get("ab_gap_hours"))
    gap = min(max(gap if gap is not None else ab_variants.DEFAULT_GAP_HOURS, 1), ab_variants.MAX_GAP_HOURS)
    try:
        await ab_tests.check_room(db, [platform], utcnow())
        a, b = ab_variants.make_pair(kind, platform, custom_text=custom_text, options=options,
                                     platform_options=platform_options, b_text=str(form.get("ab_text") or ""))
    except ab_tests.TestError as exc:
        return fail(str(exc))
    style = str(form.get("ab_style") or "")
    if kind == "wording" and style in ab_wording.STYLES:
        # Which kind of rewrite B was, so tests can later be pooled by it.
        b.description = f"new wording: {ab_wording.label(style).lower()}"
        written_by = str(form.get("ab_model") or "").strip()[:80]
        if written_by:
            b.description += f" (written by {written_by})"
    if kind == "wording":
        # B's words are not the summary: only A keeps its tone.
        b.options = {k: v for k, v in b.options.items() if k != "summary_tone"}
    for version in (a, b):
        thread = version.options.get("thread")
        problems, _notes = _shaping_notes(
            version.custom_text or "", thread, version.options, {platform: version.platform_options},
            version.options.get("image_paths") or [],
        )
        if problems:
            return fail("Version " + ("A" if version is a else "B") + ": " + " ".join(problems))

    # A never shares B's photo files: the first to go out deletes its own.
    copies: list[str] = []
    if a.options.get("image_paths"):
        for raw in a.options["image_paths"]:
            copy_path = _copy_upload(raw)
            if copy_path is None:
                discard(copies)
                return fail("A photo went missing while the versions were made; attach it again.")
            copies.append(copy_path)
        a.options["image_paths"] = copies

    earlier = await db.scalar(
        select(func.count(PostTest.id)).where(PostTest.source.in_(("compose", "curator")))
    ) or 0
    a_first = earlier % 2 == 0
    later = scheduled_time + timedelta(hours=gap)
    when = {"A": scheduled_time if a_first else later, "B": later if a_first else scheduled_time}
    try:
        test = await ab_tests.create_test(
            db,
            name=str(form.get("ab_name") or "").strip() or ab_variants.test_name(kind, custom_text),
            change_kind=kind,
            expectation=str(form.get("ab_expectation") or ""),
            variants=[("A", a.description), ("B", b.description)],
            now=utcnow(),
            source="compose",
        )
        rows = {}
        for label, version in (("A", a), ("B", b)):
            rows[label] = ScheduledPost(
                source="manual", content_type="custom_text", custom_text=version.custom_text,
                custom_headline=headline, platforms={platform: version.platform_options},
                options=version.options or None, scheduled_time=when[label], recurrence=None,
                cooldown_days=cooldown_days, status="pending",
            )
            db.add(rows[label])
        await db.flush()
        for label, row in rows.items():
            await ab_tests.add_scheduled(db, test, label, row.id)
        await db.commit()
    except ab_tests.TestError as exc:
        await db.rollback()
        discard(copies)
        return fail(str(exc))
    except Exception:
        await db.rollback()
        discard(copies)
        raise
    for row in rows.values():
        scheduler_service.register(row.id, row.scheduled_time)
    if image_paths and form.get("keep_in_library") == "on":
        await _keep_in_library(db, image_paths, form)
    first, second = ("A", "B") if a_first else ("B", "A")
    return see_other(
        f"/tests/{test.id}",
        message=f"Both versions are scheduled: {first} at {format_local(when[first])}, "
        f"{second} {gap} hours later. The test closes itself once both have their 7-day reading.",
    )


@router.post("/api/posts/{post_id}/cancel")
async def cancel_post(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    post = await db.get(ScheduledPost, post_id)
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)

    # A schedule's own series. Cancelling just this row would leave the
    # schedule saying "on" with nothing scheduled, and startup reconciliation
    # would then start it again -- so turn the schedule off properly. Safe
    # mid-send too: turning off touches no file, and the send that is under
    # way finds the schedule off and makes no next run.
    schedule = await db.get(QuoteSchedule, post.schedule_id) if post.schedule_id else None
    if post.recurrence and schedule is not None and post.status in ("pending", "processing"):
        await automation_service.turn_off(db, schedule)
        logger.info("Schedule %s turned off by cancelling post %s", schedule.id, post_id)
        return JSONResponse(
            {"ok": True, "status": "cancelled", "automation_disabled": True}
        )

    # Under the row lock, like an edit: the scheduler's claim is a conditional
    # UPDATE, so it either waits for this and finds the post cancelled, or got
    # there first and this sees 'processing'. A post mid-send is not cancelled
    # -- its photos were being deleted while Meta fetched them, and the send's
    # own result then overwrote 'cancelled' anyway. FOR UPDATE OF the post
    # alone: its quote and video are joined in, and PostgreSQL refuses to
    # lock the nullable side of an outer join.
    await db.rollback()
    post = await db.scalar(
        select(ScheduledPost)
        .where(ScheduledPost.id == post_id)
        .with_for_update(of=ScheduledPost)
        .execution_options(populate_existing=True)
    )
    if post is None:
        return JSONResponse({"error": "No such post"}, status_code=404)
    if post.status != "pending":
        message = (
            "Post is being sent right now and can no longer be cancelled."
            if post.status == "processing"
            else f"Post is {post.status}; only pending posts can be cancelled."
        )
        await db.rollback()  # releases the lock; post is not read after this
        return JSONResponse({"error": message}, status_code=400)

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
    if post.recurrence:
        # A row of a series sent again is a one-off: the series moved on when
        # this row first finished (or was stopped on purpose), and letting it
        # move on again would fork it.
        post.options = {**(post.options or {}), SERIES_HANDED_ON: True}
    await db.commit()

    claimed = await scheduler_service.claim(db, post_id)
    if claimed is None:
        return JSONResponse({"error": "Could not claim the post."}, status_code=409)

    outcome = await scheduler_service.run_claimed(db, claimed)
    if outcome is None:
        return JSONResponse(
            {"error": "The send raised an unexpected error; the post is marked failed. See the logs."},
            status_code=500,
        )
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
