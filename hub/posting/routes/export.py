"""Read-only export of what was published and how it did, for the metrics app.

The metrics app (DataSpotting/CC-CypherMetrics) pulls from here on a schedule;
this app never calls it. Everything needs ``METRICS_API_TOKEN`` (not the
dashboard login, and not the curator's token), and nothing here writes.

Each list is paged by ``after_id`` with a ``next_after_id`` to carry forward.
Engagement readings and follower snapshots are append-only, so an id cursor
sees every new one exactly once. A published post is not: it can later turn out
to be ``removed``. ``/posts`` therefore also takes ``since`` (posted on or
after), so the caller can re-read a recent window to pick up those changes.
Times are ISO 8601 in UTC with an explicit ``+00:00``.

**This is a contract the metrics app's dashboard relies on**: add fields freely, but never rename
or remove one without changing the metrics app in the same change.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.database import get_db
from hub.posting.models import (
    AccountSnapshot,
    EngagementSnapshot,
    PostComment,
    PostTest,
    PublishedPost,
    ScheduledPost,
)
from hub.posting.security import require_metrics_token
from hub.posting.services import ab_tests, post_kinds

router = APIRouter(
    prefix="/api/export",
    tags=["export"],
    dependencies=[Depends(require_metrics_token)],
)

DEFAULT_LIMIT = 500
MAX_LIMIT = 1_000
NUMBERS = ("likes", "reposts", "replies", "quotes", "views", "saves")


def _iso(when: datetime | None) -> str | None:
    """Stored datetimes are naive UTC; say so on the wire."""
    return when.replace(tzinfo=UTC).isoformat() if when else None


def _page(items: list[dict[str, Any]], after_id: int, limit: int) -> dict[str, Any]:
    """The answer shape: a page, where to resume, and whether more waits.

    ``items`` was fetched with one row over ``limit``; that extra row only says
    there is more and is not returned.
    """
    more = len(items) > limit
    items = items[:limit]
    return {
        "items": items,
        "next_after_id": items[-1]["id"] if items else after_id,
        "more": more,
    }


def _reach(extra: dict | None) -> int | None:
    """Facebook's and Instagram's reach, kept in the reading's extra; None where not reported."""
    value = (extra or {}).get("reach")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _thread_read(extra: dict | None) -> int | None:
    """How many of a thread's posts were read, from "2 of 3"; None for a post."""
    text = (extra or {}).get("thread_read")
    found = re.match(r"\s*(\d+)\s+of\s+\d+", str(text)) if text else None
    return int(found.group(1)) if found else None


_URL = re.compile(r"https?://\S+", re.IGNORECASE)


def _links(row: PublishedPost, options: dict | None) -> tuple[int | None, str | None]:
    """(how many links, where the first went). Recorded at send time since 2026-11-05; for
    an older row the count is worked out from its post's options or the text it sent, and
    the placement is unknown (None)."""
    extra = row.extra or {}
    if isinstance(extra.get("links"), int):
        return extra["links"], extra.get("link_placement")
    options = options or {}
    named = [u for u in [options.get("link"), *(options.get("links") or [])] if isinstance(u, str) and u.strip()]
    if named:
        return len(dict.fromkeys(named)), None
    return len(_URL.findall(row.text_sent or "")), None


def _link_urls(row: PublishedPost, options: dict | None) -> list[str]:
    """Every address the post linked to: its own links (wherever they went -- a link in a first
    comment or a card is not in the text) and any in the text it sent, once each, in order."""
    options = options or {}
    named = [u.strip() for u in [options.get("link"), *(options.get("links") or [])] if isinstance(u, str) and u.strip()]
    return list(dict.fromkeys(named + [u.rstrip(".,;:!?)]}'\"") for u in _URL.findall(row.text_sent or "")]))


def _post(row: PublishedPost, options: dict | None = None) -> dict[str, Any]:
    extra = row.extra or {}
    links, placement = _links(row, options)
    is_thread = post_kinds.thread_in_extra(extra)
    texts = post_kinds.thread_texts(extra)
    kind = post_kinds.post_kind(
        row.content_type, thread=is_thread, images=row.image_count or 0, origin=row.origin
    )
    return {
        "id": row.id,
        "scheduled_post_id": row.post_id,
        "platform": row.platform,
        "external_id": row.external_id,
        "permalink": row.permalink,
        "origin": row.origin,
        "status": row.status,
        "posted_at": _iso(row.posted_at),
        "scheduled_time": _iso(row.scheduled_time),
        "content_type": row.content_type,
        "kind": kind.key,
        "kind_label": kind.label,
        # The whole thread when it was one, else what this platform received.
        "text": "\n\n".join(texts) if texts else (row.text_sent or row.quote_text),
        "hashtags": row.hashtags_sent,
        "topic": row.topic,
        "image_count": row.image_count,
        "attempt_number": row.attempt_number,
        "prior_failures": row.prior_failures,
        "card_preset": row.card_preset,
        "card_theme": row.card_theme,
        "author_name": row.author_name,
        "author_field": row.author_field,
        "thread_posts": len(post_kinds.thread_ids(extra)) if is_thread else None,
        # The card's layout (split_left, overlay, ...), where a card was made.
        "card_layout": (extra.get("card") or {}).get("layout") if isinstance(extra.get("card"), dict) else None,
        "link_count": links,
        # post / comment / card / inline / thread_last; None with no link or before it was recorded.
        "link_placement": placement,
        "link_urls": _link_urls(row, options),
        # The outlet a curator post credits ("according to ..."); None for any other post.
        "news_source": _news_source(options),
        # A summary's tone key (services/summary_tones.py), from Compose or the curator; None otherwise.
        "summary_tone": _summary_tone(options),
    }


def _summary_tone(options: dict | None) -> str | None:
    tone = (options or {}).get("summary_tone")
    return tone if isinstance(tone, str) and tone else None


def _news_source(options: dict | None) -> str | None:
    news = (options or {}).get("news")
    source = news.get("source") if isinstance(news, dict) else None
    return source.strip() or None if isinstance(source, str) else None


def _reading(row: EngagementSnapshot) -> dict[str, Any]:
    extra = row.extra or {}
    head = extra.get("head")
    return {
        "id": row.id,
        "published_post_id": row.published_post_id,
        "platform": row.platform,
        "checkpoint": row.checkpoint,
        "fetched_at": _iso(row.fetched_at),
        # None means the platform does not report it, which is not zero.
        **{name: getattr(row, name) for name in NUMBERS},
        "reach": _reach(extra),
        "thread_posts": extra.get("thread_posts"),
        "thread_read": _thread_read(extra),
        "own_replies": extra.get("own_replies"),
        # The first post's own numbers when the totals are a whole thread's.
        "head": {n: head.get(n) for n in NUMBERS} if isinstance(head, dict) else None,
    }


@router.get("/posts")
async def posts(
    after_id: int = Query(0, ge=0),
    since: datetime | None = Query(None, description="Only posts made on or after this UTC time"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
):
    """Published posts, one row per platform per post, oldest id first."""
    query = select(PublishedPost).where(PublishedPost.id > after_id)
    if since is not None:
        # Naive UTC in the database; an aware time is converted, a naive one is UTC.
        since = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo else since
        query = query.where(PublishedPost.posted_at >= since)
    rows = (await db.scalars(query.order_by(PublishedPost.id).limit(limit + 1))).all()
    ids = {r.post_id for r in rows if r.post_id is not None}
    options = dict((await db.execute(
        select(ScheduledPost.id, ScheduledPost.options).where(ScheduledPost.id.in_(ids))
    )).all()) if ids else {}
    return _page([_post(r, options.get(r.post_id)) for r in rows], after_id, limit)


@router.get("/engagement")
async def engagement(
    after_id: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
):
    """Every reading of a post's numbers, never overwritten, oldest id first."""
    rows = (
        await db.scalars(
            select(EngagementSnapshot)
            .where(EngagementSnapshot.id > after_id)
            .order_by(EngagementSnapshot.id)
            .limit(limit + 1)
        )
    ).all()
    return _page([_reading(r) for r in rows], after_id, limit)


@router.get("/followers")
async def followers(
    after_id: int = Query(0, ge=0),
    since: date | None = Query(None, description="Only days on or after this UTC date"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
):
    """Follower counts, one per platform per UTC day.

    Re-reading a day replaces its row in place (same id), which an id cursor
    cannot see; the caller re-reads the last few days with ``since``, as it
    does for posts.
    """
    query = select(AccountSnapshot).where(AccountSnapshot.id > after_id)
    if since is not None:
        query = query.where(AccountSnapshot.day >= since)
    rows = (await db.scalars(query.order_by(AccountSnapshot.id).limit(limit + 1))).all()
    items = [
        {
            "id": r.id,
            "platform": r.platform,
            "day": r.day.isoformat() if isinstance(r.day, date) else None,
            "taken_at": _iso(r.taken_at),
            "followers": r.followers,
        }
        for r in rows
    ]
    return _page(items, after_id, limit)


@router.get("/comments")
async def comments(
    after_id: int = Query(0, ge=0),
    since: datetime | None = Query(None, description="Only comments read (or read again) on or after this UTC time"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
):
    """Comments and replies under the account's posts, oldest id first.

    A comment read again keeps its id and gets new likes or text, which an id cursor
    cannot see; the caller re-reads a recent window with ``since`` (by when it was read),
    as it does for posts. ``own`` is the account itself answering.
    """
    query = select(PostComment).where(PostComment.id > after_id)
    if since is not None:
        since = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo else since
        query = query.where(PostComment.fetched_at >= since)
    rows = (await db.scalars(query.order_by(PostComment.id).limit(limit + 1))).all()
    items = [
        {
            "id": r.id,
            "published_post_id": r.published_post_id,
            "platform": r.platform,
            "external_id": r.external_id,
            "parent_external_id": r.parent_external_id,
            "author_handle": r.author_handle,
            "author_name": r.author_name,
            "text": r.text,
            "posted_at": _iso(r.posted_at),
            "likes": r.likes,
            "own": bool(r.own),
            "fetched_at": _iso(r.fetched_at),
        }
        for r in rows
    ]
    return _page(items, after_id, limit)


@router.get("/tests")
async def tests(
    after_id: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
):
    """A/B tests: each version's posts (``published_post_id`` as in ``/posts``) and the verdict.

    A test changes after it is made -- posts are added, it closes, it is excluded --
    so the caller re-reads them all each time; there are only ever a few hundred.
    ``change_kind`` is what the test changed, for pooling tests that changed the same
    thing; ``B`` is the changed version by convention. ``verdict`` is the comparison
    kept when the test closed (per platform: checkpoint, winner, margin, and each
    version's interactions, followers and per-1k), None while it runs. ``excluded``
    tests are left out of any total. ``waiting_scheduled_post_ids`` are posts still to
    go out.
    """
    found = (
        await db.scalars(select(PostTest.id).where(PostTest.id > after_id).order_by(PostTest.id).limit(limit + 1))
    ).all()
    items = []
    for test_id in found:
        test = await ab_tests.load_test(db, test_id)
        entries = await ab_tests.variant_posts(db, test)
        items.append(
            {
                "id": test.id,
                "name": test.name,
                "change_kind": test.change_kind,
                "expectation": test.expectation,
                "status": test.status,
                "excluded": bool(test.excluded),
                "excluded_reason": test.excluded_reason,
                "source": test.source,
                "created_at": _iso(test.created_at),
                "closed_at": _iso(test.closed_at),
                "verdict": test.verdict,
                "variants": [
                    {
                        "label": e.variant.label,
                        "description": e.variant.description,
                        "published_post_ids": [p.id for p in e.posts],
                        "waiting_scheduled_post_ids": [w.id for w in e.waiting],
                    }
                    for e in entries
                ],
            }
        )
    return _page(items, after_id, limit)


@router.get("/ping")
async def ping():
    """Lets the metrics app check its token and the route before a pull."""
    return JSONResponse({"ok": True})
