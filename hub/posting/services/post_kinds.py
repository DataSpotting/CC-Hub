"""What kind of post something is, in one place.

The database's ``content_type`` is how a post is *built*; what the operator
means by "what type is this" also includes whether it is a thread and whether a
photo went with it, and a post found on an account that this app did not send
has no content type at all. ``post_kind`` folds those into one small label, so
every list, badge and chart says the same thing.

Pure: it never reads the database, so the callers decide where thread-ness and
photo counts come from (the sent row's ``extra`` or a queued post's options).
"""

from __future__ import annotations

from dataclasses import dataclass

#: The label for each stored ``content_type``: filters and the calendar use it
#: directly, and ``post_kind`` starts from it.
CONTENT_TYPE_NAMES = {
    "custom_text": "Text post",
    "quote": "Quote (text)",
    "quote_image": "Quote card",
    "image": "Photo post",
    "custom_card": "Own-photo card",
    "news_link": "News link",
    "video": "Video",
}

OUTSIDE = "outside"

#: Variants a content type takes on when something else is true of it.
_WITH_PHOTO = {
    "custom_text": ("text_photo", "Text + photo"),
    "quote": ("quote_photo", "Quote + photo"),
}


@dataclass(frozen=True, slots=True)
class Kind:
    key: str
    label: str


def post_kind(
    content_type: str | None,
    *,
    thread: bool = False,
    images: int = 0,
    origin: str = "system",
) -> Kind:
    """The kind of a post.

    A thread is the more specific thing to know, so it wins over the plain text
    or news type it was built as. A post the app did not send has no content
    type; an unknown one (a future type) shows its own name rather than failing.
    """
    if origin == "manual" or not content_type:
        return Kind(OUTSIDE, "Posted outside the app")
    if thread and content_type in ("custom_text", "news_link"):
        return Kind("thread", "Thread")
    if images > 0 and content_type in _WITH_PHOTO:
        key, label = _WITH_PHOTO[content_type]
        return Kind(key, label)
    label = CONTENT_TYPE_NAMES.get(content_type)
    return Kind(content_type, label or content_type.replace("_", " ").capitalize())


def thread_in_extra(extra: dict | None) -> bool:
    """Whether a sent row says it went out as a thread.

    Progress is saved in two places: with the first post (``response.thread``,
    which lists every post the thread was cut into) and, once a thread is
    finished or continued, as ``extra.thread`` with a ``total``.
    """
    extra = extra or {}
    saved = extra.get("thread")
    if isinstance(saved, dict) and (saved.get("total") or 0) > 1:
        return True
    response = extra.get("response")
    progress = response.get("thread") if isinstance(response, dict) else None
    return isinstance(progress, dict) and len(progress.get("posts") or []) > 1


def thread_texts(extra: dict | None) -> list[str] | None:
    """Every post of a sent thread, the first first, or None when it is not one.

    The texts are saved with the first post (``response.thread.posts``), so a
    thread can be read as a whole long after it went out. Only posts that went
    out count, and a thread of one sent post is just that post (None). Kept as
    strings only: this is read back from JSON and must never raise.
    """
    response = (extra or {}).get("response")
    progress = response.get("thread") if isinstance(response, dict) else None
    posts = progress.get("posts") if isinstance(progress, dict) else None
    if not isinstance(posts, list) or len(posts) < 2:
        return None
    # A thread that stopped part-way has posts that never went out: not part of
    # what was read, said or earned.
    sent = len(thread_ids(extra))
    texts = [str(p) for p in (posts[:sent] if sent else posts)]
    return texts if len(texts) > 1 else None


def thread_ids(extra: dict | None) -> list[str]:
    """The ids of the posts of a thread that actually went out, the first first.

    ``extra.thread.ids`` is rewritten after every reply, so it is the one to
    read; the copy under ``response.thread`` was taken when only the first post
    existed. A thread cut short has fewer ids than posts, and only those are
    posts that can be read back.
    """
    saved = (extra or {}).get("thread")
    ids = saved.get("ids") if isinstance(saved, dict) else None
    if not isinstance(ids, list):
        response = (extra or {}).get("response")
        progress = response.get("thread") if isinstance(response, dict) else None
        ids = progress.get("ids") if isinstance(progress, dict) else None
    return [str(i) for i in ids or [] if i]


def kind_of_scheduled(post) -> Kind:
    """The kind of a queued or finished ``ScheduledPost``.

    Thread-ness and the photo count live in its options. Imported here, not at
    the top: content_builder pulls in the whole posting stack.
    """
    from hub.posting.services.content_builder import thread_options

    options = post.options or {}
    return post_kind(
        post.content_type,
        thread=thread_options(options) is not None,
        images=len(options.get("image_paths") or []),
        origin="system",
    )


def kind_of_published(row) -> Kind:
    """The kind of a sent ``PublishedPost`` (or anything with the same fields)."""
    return post_kind(
        row.content_type,
        thread=thread_in_extra(row.extra),
        images=row.image_count or 0,
        origin=row.origin or "system",
    )
