"""A/B tests made from a draft: a twin that differs in one thing, and scheduling the pair.

The posting app holds the tests themselves (its ``post_tests``) and compares how
each version did; this makes the two versions and hands each over with an ``ab``
note naming the test (``ref``), its version and what it changes. The change kinds are
posting's contract -- keep the keys the same as its ``CHANGE_KINDS``. Version B's wording comes
through the hub's one rewrite check (``hub.core.ab_wording``), shared with Compose.

B is always the version *with* the thing (the photo, the hashtags, the new
wording), so the posting app's pooled "B won" reads as "the change won". For a
photo, meme or hashtag test the draft as it stands is B and its twin, A, is made
without; for a wording test the draft is A and the model writes B.

A pair is two article posts about one story -- the one exception to "one post
per story shares its link": the twin is made here, never through Draft, so the
check that enforces that rule is not reached.
"""

from __future__ import annotations

import shutil
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from hub.core import ab_wording
from hub.core.ab_wording import SCHEMA, STYLES
from hub.curator import media, threads
from hub.curator.collection import get_state, set_state
from hub.curator.models import PublishedPost
from hub.curator.posting import EditRejected

CHANGES: dict[str, str] = {
    "wording": "Wording",
    "photo": "Photo or no photo",
    "meme": "Meme or no meme",
    "hashtags": "Hashtags or none",
}
DEFAULT_GAP_HOURS = 4
MAX_GAP_HOURS = 48
#: How many pairs have been scheduled, so the first slot alternates between A and B.
ORDER_KEY = "ab_pairs_scheduled"

def twin_id(post: PublishedPost) -> int | None:
    return (post.ab or {}).get("twin_id")


async def rewrite(ollama, original: str, style: str, limit: int | None) -> str:
    """Version B's wording from ``ollama`` (an OllamaClient), through the hub's one rewrite
    check (``hub.core.ab_wording``). Raises EditRejected, said plainly."""

    async def ask(messages):
        return await ollama.chat(messages, SCHEMA)

    try:
        return await ab_wording.rewrite(ask, original, style, limit)
    except ab_wording.RewriteRefused as exc:
        raise EditRejected(f"{ollama.model} could not keep to the rules ({exc}). "
                           "Try another style or model, or write version B yourself.") from None
    except ValueError as exc:
        raise EditRejected(str(exc)) from None


def _without_marks(text: str | None, key: str) -> str | None:
    """A thread's text with one kind of directive line taken out of every post
    (``images`` for @photo, ``hashtags`` for @tags); other text as it is."""
    parts, meta = threads.parts_of(text), threads.part_settings(text)
    if not parts or not meta:
        return text
    return threads.with_marks(parts, [{k: v for k, v in m.items() if k != key} for m in meta])


def _copy_images(post: PublishedPost) -> list[dict] | None:
    """Fresh copies of a post's photos: the droplet deletes each post's own once it goes."""
    entries = []
    for entry in media.images_of(post):
        source = media.path_of(str(entry.get("file") or ""))
        if source is None:
            raise EditRejected("A photo on this draft is missing; remove it and add it again first.")
        copy = media.media_dir() / f"{uuid.uuid4().hex}{source.suffix}"
        shutil.copyfile(source, copy)
        entries.append({"file": copy.name, "media_id": None})
    return entries or None


async def make_twin(
    session: AsyncSession,
    post: PublishedPost,
    *,
    change: str,
    expectation: str = "",
    name: str = "",
    style: str = "",
    ollama=None,
    text_limit: int | None = None,
) -> PublishedPost:
    """Add the other version of ``post`` as a new draft, and mark both. Not committed."""
    if post.status != "draft":
        raise EditRejected("Only a draft can be made into an A/B test.")
    if post.ab:
        raise EditRejected("This draft is already one version of an A/B test.")
    if change not in CHANGES:
        raise EditRejected("Pick what the test changes.")
    if len(post.platforms or {}) != 1:
        raise EditRejected("Tick exactly one platform and save first: both versions go to the same followers.")
    text = (post.text or "").strip()
    twin = PublishedPost(
        article_id=post.article_id, headline=post.headline, body=post.body, text=post.text,
        hashtags=list(post.hashtags or []), topic=post.topic, platforms=dict(post.platforms or {}),
        idempotency_key=uuid.uuid4().hex, status="draft", model_version=post.model_version,
        link=post.link, kind=post.kind, extra_links=list(post.extra_links or []) or None,
        thread=dict(post.thread) if post.thread else None,
    )
    model = None
    if change in ("photo", "meme"):
        if not post.images:
            raise EditRejected(f"Attach the {'meme' if change == 'meme' else 'photo'} first: "
                               "this draft is then B, and its twin the same post without.")
        if not text:
            raise EditRejected("Without the photo there would be nothing left to post: write some text too.")
        twin.images = None
        twin.text = _without_marks(post.text, "images")
        mine, theirs = "B", "A"
        descriptions = ({"A": "no meme", "B": "with the meme"} if change == "meme"
                        else {"A": "no photo", "B": "with the photo"})
    elif change == "hashtags":
        if not post.hashtags:
            raise EditRejected("Add the hashtags first: this draft is then B, and its twin the same post without.")
        twin.hashtags = []
        twin.text = _without_marks(post.text, "hashtags")
        twin.images = _copy_images(post)
        mine, theirs = "B", "A"
        descriptions = {"A": "no hashtags", "B": "with hashtags"}
    else:  # wording
        if threads.parts_of(post.text):
            raise EditRejected("A wording test takes a single post, not a thread.")
        if not text:
            raise EditRejected("Write the draft first: version B's wording starts from it.")
        if ollama is None:
            raise EditRejected("Ollama is needed to write version B.")
        twin.text = await rewrite(ollama, text, style, text_limit)
        twin.images = _copy_images(post)
        model = ollama.model
        twin.model_version = model
        mine, theirs = "A", "B"
        descriptions = {"A": "as written", "B": f"new wording: {STYLES[style][0].lower()} (written by {model})"}

    session.add(twin)
    await session.flush()
    ref = uuid.uuid4().hex
    common = {
        "ref": ref,
        "change": change,
        "name": (name or "").strip()[:200] or f"{CHANGES[change]}: {(post.headline or text)[:60]}",
        "expectation": (expectation or "").strip()[:2000] or None,
    }
    post.ab = {**common, "label": mine, "twin_id": twin.id, "description": descriptions[mine]}
    twin.ab = {**common, "label": theirs, "twin_id": post.id, "description": descriptions[theirs]}
    twin.draft_note = f"Version {theirs} of an A/B test with post #{post.id}: {descriptions[theirs]}."
    return twin


def handoff(post: PublishedPost) -> dict[str, Any] | None:
    """The ``ab`` field of the posting app's hand-off, or None for an ordinary post."""
    ab = post.ab or {}
    if not ab.get("ref"):
        return None
    return {key: ab.get(key) for key in ("ref", "label", "change", "name", "description", "expectation")}


async def pair_times(session: AsyncSession, first_at: datetime, gap_hours: int) -> dict[str, datetime]:
    """When A and B go out: ``gap_hours`` apart, the first slot alternating from pair to pair."""
    gap = timedelta(hours=min(max(gap_hours, 1), MAX_GAP_HOURS))
    state = await get_state(session, ORDER_KEY)
    count = int(state.get("count") or 0)
    await set_state(session, ORDER_KEY, {"count": count + 1})
    a_first = count % 2 == 0
    return {"A": first_at if a_first else first_at + gap, "B": first_at + gap if a_first else first_at}
