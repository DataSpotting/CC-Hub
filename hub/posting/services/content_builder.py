"""Turn a ScheduledPost row into the PostContent an adapter can publish.

Kept apart from posting_service so the "what to say" decisions (which quote,
which author photo, what the card looks like) stay separate from the "send it
and record what happened" mechanics.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.core import threads
from hub.posting.models import AuthorImage, PublishedPost, ScheduledPost
from hub.posting.services.platforms.base import PostContent

logger = logging.getLogger(__name__)


class ContentUnavailable(Exception):
    """Content cannot be built, and retrying will not change that.

    Raised when the quote pool is exhausted, or a video/quote referenced by the
    post has gone missing. The caller marks the post skipped with this reason
    rather than burning retries on it.
    """


def format_quote_text(quote_text: str, author_name: str | None) -> str:
    """The standard text form of a quote post."""
    text = (quote_text or "").strip()
    if text and not text.startswith(('"', "\u201c")):
        text = f"\u201c{text}\u201d"
    if author_name:
        text = f"{text}\n\n— {author_name}"
    return text


async def build_content(
    session: AsyncSession, post: ScheduledPost
) -> tuple[PostContent, dict]:
    """Build the content for a post.

    Returns the content plus a dict of side effects the caller should persist
    after a successful send (quote usage counters, the generated image path) --
    so nothing is marked as used for a post that never went out.
    """
    content_type = post.content_type
    side_effects: dict = {}

    if content_type == "custom_text":
        parts, numbered = thread_parts(post)
        links = post_links(post.options)
        copies = await _attached_copy_map(post)
        return (
            PostContent(
                text=post.custom_text or "",
                headline=post.custom_headline,
                link=links[0] if links else None,
                links=links,
                thread_link_last=(post.options or {}).get("thread_link") == "last",
                image_paths=list(copies.values()),
                image_alt=((post.options or {}).get("image_alt") or None),
                thread=parts,
                thread_numbered=numbered,
                hashtags=post_hashtags(post.options),
                **thread_extras(post, copies),
            ),
            side_effects,
        )

    if content_type in ("quote", "quote_image"):
        return await _build_quote_content(session, post, side_effects)

    if content_type == "news_link":
        options = post.options or {}
        link = options.get("link")
        # Where the link goes -- the text or a first comment -- is decided per
        # platform at send time (posting_service._place_link), so it is kept
        # out of the text here. Posts from the news curator also carry the
        # hashtags and Threads topic that describe the kind of story.
        if options.get("news"):
            side_effects["news"] = options["news"]
        # A curator post can be a thread too, with its link on the first post
        # or the last; a post that is only commentary has no link at all.
        parts, numbered = thread_parts(post)
        copies = await _attached_copy_map(post)
        return (
            PostContent(
                text=post.custom_text or "",
                headline=post.custom_headline,
                link=link or None,
                links=post_links(options),
                thread=parts,
                thread_numbered=numbered,
                thread_link_last=options.get("thread_link") == "last",
                image_paths=list(copies.values()),
                hashtags=[str(t) for t in options.get("hashtags") or []],
                topic=(options.get("topic") or None),
                **thread_extras(post, copies),
            ),
            side_effects,
        )

    if content_type == "image":
        return await _build_image_content(post, side_effects)

    if content_type == "custom_card":
        return await _build_custom_card_content(session, post, side_effects)

    if content_type == "video":
        raise ContentUnavailable(
            "Video posting is not built yet. Whisper transcription and FFmpeg "
            "caption burning are planned as a worker on a local machine, not "
            "on the droplet."
        )

    raise ContentUnavailable(f"Unknown content type: {content_type!r}")


def post_links(options: dict | None) -> list[str]:
    """A post's links in order: ``options["link"]`` (a news post's own) first,
    then ``options["links"]``. The text places them with [link 1], [link 2]..."""
    options = options or {}
    found: list[str] = []
    for raw in [options.get("link"), *(options.get("links") or [])]:
        link = str(raw or "").strip()
        if link and link not in found:
            found.append(link)
    return found


def post_hashtags(options: dict | None) -> list[str]:
    """The hashtags typed on the post itself, in order. Each platform that
    uses hashtags gets as many as fit (posting_service._fit_tags)."""
    return [str(t) for t in (options or {}).get("hashtags") or [] if str(t).strip()]


def thread_parts(post: ScheduledPost) -> tuple[list[str], bool]:
    """The parts a post is sent as where a platform threads, and numbering.

    With ``auto_thread`` and no parts of its own the text is one part: split
    into a thread only where it is too long, and sent as the single post it
    is everywhere else.
    """
    thread = thread_options(post.options)
    if thread:
        return thread["parts"], thread["numbered"]
    if (post.options or {}).get("auto_thread") and post.custom_text:
        return [post.custom_text], bool((post.options or {}).get("thread_numbered"))
    return [], False


def thread_options(options: dict | None) -> dict | None:
    """A post's thread, ``{"parts": [...], "numbered": bool, "meta": [...]}``, or None.

    ``meta`` has one entry per part -- ``{"images": [position, ...], "hashtags":
    [...], "topic": "..."}``, any key left out when the part has none -- and is
    stored only when some part has something, so a plain thread keeps the shape
    it always had. The only reader of ``options["thread"]``: anything malformed
    is no thread, and a thread of one part is just a post.
    """
    raw = (options or {}).get("thread")
    if not isinstance(raw, dict):
        return None
    stored_meta = raw.get("meta") if isinstance(raw.get("meta"), list) else []
    parts: list[str] = []
    meta: list[dict] = []
    for index, part in enumerate(raw.get("parts") or []):
        if not str(part).strip():
            continue
        parts.append(str(part).strip())
        meta.append(part_meta(stored_meta[index] if index < len(stored_meta) else None))
    if len(parts) < 2:
        return None
    return {"parts": parts, "numbered": bool(raw.get("numbered")), "meta": meta}


#: More than this on one part of a thread reads as spam, as on one post.
MAX_PART_HASHTAGS = 15
#: Threads rejects a topic over this or containing any of these.
MAX_PART_TOPIC = threads.MAX_TOPIC
TOPIC_FORBIDDEN = threads.TOPIC_FORBIDDEN


def part_meta(raw: object) -> dict:
    """One thread part's own settings, healed: photo positions (indices into
    ``options["image_paths"]``), cleaned hashtags and a Threads topic.

    Saving a form checks harder (see ``app.routes.posts.read_thread``); this is
    what a stored value is read through, so old or hand-edited data cannot
    break a send.
    """
    from hub.posting.services.hashtags import clean_tag

    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    images = [i for i in raw.get("images") or [] if isinstance(i, int) and not isinstance(i, bool) and i >= 0]
    if images:
        out["images"] = list(dict.fromkeys(images))
    tags: list[str] = []
    for tag in raw["hashtags"] if isinstance(raw.get("hashtags"), list) else []:
        cleaned = clean_tag(str(tag))
        if cleaned and cleaned.lower() not in {t.lower() for t in tags}:
            tags.append(cleaned)
    if tags:
        out["hashtags"] = tags[:MAX_PART_HASHTAGS]
    topic = " ".join(str(raw.get("topic") or "").split())
    if topic and not any(c in topic for c in TOPIC_FORBIDDEN):
        out["topic"] = topic[:MAX_PART_TOPIC]
    return out


def thread_extras(post: ScheduledPost, copies: dict[int, Path]) -> dict:
    """The per-part photos, hashtags and topics of a thread, as ``PostContent``
    fields (``thread_images`` ...), or nothing for a thread without any.

    A photo no part claims goes on the first post, which is where every photo
    went before photos could be placed. ``copies`` maps a photo's position to
    its sendable copy; a photo whose copy could not be made is simply absent.
    """
    return extras_for(thread_options(post.options), copies)


def extras_for(thread: dict | None, copies: dict[int, Path]) -> dict:
    """``thread_extras`` for a thread already read with ``thread_options``."""
    if not thread or not any(thread["meta"]):
        return {}
    claimed = {i for m in thread["meta"] for i in m.get("images", [])}
    images: list[list[Path]] = []
    for index, meta in enumerate(thread["meta"]):
        mine = [copies[i] for i in meta.get("images", []) if i in copies]
        if index == 0:
            mine += [path for i, path in copies.items() if i not in claimed]
        images.append(mine)
    return {
        "thread_images": images if any(m.get("images") for m in thread["meta"]) else [],
        "thread_hashtags": [m.get("hashtags", []) for m in thread["meta"]],
        "thread_topics": [m.get("topic", "") for m in thread["meta"]],
    }


async def _public_copy(original: Path, target: Path) -> None:
    """Make the sendable copy of one photo, unless a retry already made it.

    An animated GIF is copied as it is -- flattening it to a JPEG would keep one
    frame -- and every other photo is normalised to a JPEG.
    """
    import asyncio

    from hub.posting.services import image_service

    if not target.is_file():
        if target.suffix == ".gif":
            await asyncio.to_thread(image_service.make_public_gif, original, target)
        else:
            await asyncio.to_thread(image_service.make_public_jpeg, original, target)


def sendable_path(path: Path) -> Path:
    """``path`` named as it will be sent: a GIF that does not move is sent as a
    JPEG, so only an animated one keeps ``.gif``. For checks that run before
    any copy is made (Compose's notes and the curator's validation)."""
    from hub.posting.services import image_service

    path = Path(path)
    if path.suffix.lower() == ".gif" and not image_service.is_animated_gif(path):
        return path.with_suffix(".jpg")
    return path


async def _copy_target(post_id: int, index: int, original: Path) -> Path:
    """Where photo ``index`` is sent from: ``.gif`` for an animated GIF, else
    the usual ``.jpg``. A retry whose upload is already gone finds the copy it
    made by whichever of the two exists."""
    import asyncio

    from hub.posting.services import image_service

    jpg, gif = public_image_path(post_id, index), public_image_path(post_id, index, gif=True)
    if original.suffix.lower() != ".gif":
        return jpg
    if not original.is_file():
        return gif if gif.is_file() else jpg
    animated = await asyncio.to_thread(image_service.is_animated_gif, original)
    return gif if animated else jpg


async def _attached_copy_map(post: ScheduledPost) -> dict[int, Path]:
    """The operator's photos on a text, quote or link post, as public copies,
    keyed by the photo's position in ``image_paths``.

    Sent from ``generated/post-<id>.jpg`` exactly as an image post is, never
    from the upload: uploads are private, and Instagram and Threads fetch by
    URL, so a raw upload path was refused by both. Unlike an image post the
    photo is an extra here -- one that is missing or unreadable is logged and
    left out rather than stopping the post. Named by the photo's position in
    ``image_paths`` so ``image_post_files`` can find every copy again; the
    position is also what a thread's per-post photos refer to.
    """
    copies: dict[int, Path] = {}
    for index, raw in enumerate((post.options or {}).get("image_paths", []) or []):
        original = Path(raw)
        target = await _copy_target(post.id, index, original)
        if not original.is_file() and not target.is_file():
            logger.warning("Post %s references a missing image: %s", post.id, raw)
            continue
        try:
            await _public_copy(original, target)
        except (OSError, ValueError) as exc:
            logger.warning("Post %s: image %s could not be read: %s", post.id, raw, exc)
            continue
        copies[index] = target
    return copies


async def _attached_public_copies(post: ScheduledPost) -> list[Path]:
    """``_attached_copy_map`` as a list, for posts that cannot place photos."""
    return list((await _attached_copy_map(post)).values())


def public_image_path(post_id: int, index: int = 0, *, gif: bool = False) -> Path:
    """Where one of an image post's sendable copies lives.

    Under ``generated/`` because that is the only folder Meta can fetch from.
    A fixed name per post and position, so a retry reuses the file rather than
    making another, and so the files can be found again to delete. The first
    keeps the plain ``post-<id>.jpg`` a single-photo post always had. An
    animated GIF is the one photo sent as ``.gif``.
    """
    from hub.posting.config import settings

    suffix = "" if index == 0 else f"-{index + 1}"
    return settings.generated_dir / f"post-{post_id}{suffix}{'.gif' if gif else '.jpg'}"


def copy_variants(post_id: int, index: int) -> list[Path]:
    """Every file one photo position can have put on disk: the JPEG copy,
    Instagram's cropped variant of it, and the GIF copy."""
    jpg = public_image_path(post_id, index)
    return [jpg, jpg.with_name(f"{jpg.stem}-ig.jpg"), public_image_path(post_id, index, gif=True)]


async def _build_custom_card_content(
    session: AsyncSession, post: ScheduledPost, side_effects: dict
) -> tuple[PostContent, dict]:
    """A card drawn from the operator's own photo and a quote they typed.

    The card is rendered here, at send time, from the stored upload and the
    options saved with the post -- the same function the Compose preview calls,
    so what was previewed is what goes out. It lands at ``post-<id>.jpg``, the
    name image posts use, which is what makes the public URL, the Instagram
    crop, retry reuse and the delete-after-posting all work unchanged.
    """
    import asyncio

    from hub.posting.services import image_service, settings_service

    options = post.options or {}
    card = image_service.normalise_card_options(options.get("card"))
    sources = [Path(p) for p in options.get("image_paths", []) or []]

    target = public_image_path(post.id)
    if not target.is_file():
        if not sources or not sources[0].is_file():
            raise ContentUnavailable(
                "The photo for this card is missing from disk, so there is "
                "nothing to draw it on. Compose it again."
            )
        try:
            await asyncio.to_thread(
                image_service.render_custom_card_sync, sources[0], card, target
            )
        except image_service.ImageRenderError as exc:
            raise ContentUnavailable(str(exc)) from exc

    theme = f"{card['shadow']}|{card['highlight']}" if card["duotone"] else ""
    side_effects["generated_image_path"] = str(target)
    side_effects["card"] = {"preset": card["shape"], "theme": theme, "attribution": None}
    side_effects["card_extra"] = {
        key: card[key] for key in ("duotone", *image_service.DEFAULT_CARD_STYLE)
    }
    # No quote row: the words live only on the card, and the history keeps them.
    side_effects["snapshot"] = {
        "quote_id": None,
        "quote_text": card["text"],
        "author_name": card["attribution"] or None,
        "author_field": None,
    }

    # The post's own tags first, then the standard ones if asked for.
    hashtags: list[str] = post_hashtags(options)
    topic: str | None = None
    if card["add_hashtags"]:
        # Opt-in per post. The standard tags, without the label tag: a card of
        # your own has no author field to make one from.
        tags = await settings_service.get_quote_tags(session)
        if tags.enabled:
            hashtags += list(tags.hashtags)
            topic = tags.threads_topic or None

    alt = card["text"] + (f" \u2014 {card['attribution']}" if card["attribution"] else "")
    return (
        PostContent(
            text=post.custom_text or "",
            headline=post.custom_headline,
            image_paths=[target],
            image_alt=alt[:1000],
            hashtags=hashtags,
            topic=topic,
        ),
        side_effects,
    )


async def _build_image_content(
    post: ScheduledPost, side_effects: dict
) -> tuple[PostContent, dict]:
    """Photos with an optional caption, each sent from a normalised JPEG copy."""
    raw_paths = [Path(p) for p in (post.options or {}).get("image_paths", []) or []]
    if not raw_paths:
        raise ContentUnavailable(
            "This image post has no photos attached, so there is nothing to send."
        )

    copies: list[Path] = []
    for index, original in enumerate(raw_paths):
        target = await _copy_target(post.id, index, original)
        # Rebuilt only when absent, so a retry reuses the copy it already made.
        if not target.is_file():
            if not original.is_file():
                raise ContentUnavailable(
                    f"Photo {index + 1} of this post is missing from disk, so "
                    "there is nothing to send. Compose it again."
                )
            try:
                await _public_copy(original, target)
            except (OSError, ValueError) as exc:
                raise ContentUnavailable(
                    f"Photo {index + 1} could not be read: {exc}"
                ) from exc
        copies.append(target)

    side_effects["generated_image_path"] = str(copies[0])
    options = post.options or {}
    return (
        PostContent(
            text=post.custom_text or "",
            headline=post.custom_headline,
            image_paths=copies,
            image_alt=(options.get("image_alt") or None),
            hashtags=post_hashtags(options),
        ),
        side_effects,
    )


async def _photo_already_sent(session: AsyncSession, post: ScheduledPost):
    """The author photo this post's card already went out with, if any.

    A retry after a partial failure sends the same post to the platforms that
    missed it. The rotation has moved on by then -- the photo's turn was used
    when the first platform took it -- so picking again would send them a
    different card. The history row is where the photo that was sent is kept.
    """
    if post.id is None:
        return None
    return await session.scalar(
        select(AuthorImage)
        .join(PublishedPost, PublishedPost.author_image_id == AuthorImage.id)
        .where(PublishedPost.post_id == post.id)
        .order_by(PublishedPost.id)
        .limit(1)
    )


async def _build_quote_content(
    session: AsyncSession, post: ScheduledPost, side_effects: dict
) -> tuple[PostContent, dict]:
    """Resolve a quote post, selecting one from the rotation if needed."""
    from hub.posting.services import quote_service

    quote = post.quote

    # A recurring series carries no quote until it fires: the whole point is to
    # pick a fresh one each time, respecting the cooldown.
    if quote is None:
        from hub.posting.services.platforms import registry
        from hub.posting.services.posting_service import normalise_platforms

        options = post.options or {}
        # Never pick something a target is certain to reject: a 700-character
        # quote sent to Bluesky is a failed post, not a long one.
        caps = registry.text_caps(normalise_platforms(post.platforms))
        max_chars = caps["max_chars"]

        quote = await quote_service.select_quote(
            session,
            cooldown_days=post.cooldown_days,
            pool=quote_service.QuotePool.from_options(options),
            rotation=options.get("rotation") or "pool",
            **caps,
        )
        if quote is None:
            limit_note = (
                f" and short enough for {max_chars} characters" if max_chars else ""
            )
            raise ContentUnavailable(
                f"No quote is available: every active quote{limit_note} has "
                f"been posted within the last {post.cooldown_days} days. Add "
                f"more quotes, or shorten the cooldown for this schedule."
            )
        side_effects["quote_id"] = quote.id

    author_name = quote.author.name if quote.author else None
    text = format_quote_text(quote.text, author_name)

    image_paths: list[Path] = []
    card_alt: str | None = None
    if post.content_type == "quote_image":
        from hub.posting.services import image_service

        options = post.options or {}
        card = await image_service.render_quote_card(
            session,
            quote=quote,
            preset=options.get("image_preset", "square"),
            style=options.get("card_style"),
            author_image=await _photo_already_sent(session, post),
        )
        image_paths = [card.path]
        side_effects["generated_image_path"] = str(card.path)
        if card.author_image_id is not None:
            side_effects["author_image_id"] = card.author_image_id
        side_effects["card"] = {
            "preset": card.preset,
            "theme": card.theme,
            "attribution": card.attribution,
        }
        if card.style:
            side_effects["card_extra"] = card.style
        # Describes the picture, not the quote: the words are already the post.
        shadow, _, highlight = (card.theme or "").partition("|")
        card_alt = image_service.card_alt_text(
            author_name,
            card.credit_name,
            image_service.colour_tone(shadow, highlight),
            card.background_used,
        )
    else:
        # A plain quote post has no generated card, but the operator can
        # still attach their own photo the same way custom_text/news_link do.
        image_paths = await _attached_public_copies(post)

    from hub.posting.services import settings_service
    from hub.posting.services.hashtags import label_hashtag

    # What was posted, as it was: the quote can be edited or deleted later, and
    # the history row keeps this copy.
    side_effects["snapshot"] = {
        "quote_id": quote.id,
        "quote_text": quote.text,
        "author_name": author_name,
        "author_field": quote.author.field if quote.author else None,
    }

    tags = await settings_service.get_quote_tags(session)
    hashtags: list[str] = []
    topic: str | None = None
    if tags.enabled:
        hashtags = list(tags.hashtags)
        label = label_hashtag(quote.author.field if quote.author else None)
        if tags.include_label and label:
            hashtags.append(label)
        topic = tags.threads_topic or None

    return (
        PostContent(
            text=text,
            # Reddit needs a title; the quote itself is the natural one.
            headline=post.custom_headline or _quote_headline(quote.text, author_name),
            image_paths=image_paths,
            image_alt=card_alt
            or (f"{quote.text} — {author_name}" if author_name else quote.text),
            hashtags=hashtags,
            topic=topic,
        ),
        side_effects,
    )


def _quote_headline(quote_text: str, author_name: str | None, limit: int = 280) -> str:
    """A title for platforms that require one, trimmed on a word boundary.

    Never longer than ``limit``, whatever it is handed. A long enough author
    name drives the budget to zero or below, and ``text[:budget - 1]`` then
    counts from the end -- so instead of trimming it returned nearly the whole
    quote, and Reddit rejected the submission as over its 300-character title
    cap. The authors.name column is 255, which keeps the budget positive
    today; this does not depend on that staying true.
    """
    text = (quote_text or "").strip()
    suffix = f" — {author_name}" if author_name else ""

    if len(suffix) >= limit:
        # No room for any quote. Keep the attribution, cut it to fit.
        return suffix[:limit]

    budget = limit - len(suffix)

    if len(text) > budget:
        trimmed = text[: budget - 1]
        if " " in trimmed:
            trimmed = trimmed.rsplit(" ", 1)[0]
        text = trimmed + "…"

    return f"{text}{suffix}"
