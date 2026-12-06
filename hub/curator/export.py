"""The read-only export the metrics app pulls (DataSpotting/CC-CypherMetrics): each post handed to
the posting app, with what the curator knows about its story and the posting app does not -- your
rating and its reasons, the outlet and its outside rating, the story's score, how fast it went out,
and whether you changed the model's draft.

The metrics app joins it to the posting app's posts by ``droplet_post_id`` (the posting app's
``scheduled_posts.id``). It pulls, this app never pushes, as with the posting app's export. Its own
token (``METRICS_API_TOKEN``), never the login: the metrics app runs unattended. A contract: add
fields freely, never rename or remove one without changing the metrics app in the same change.
"""
from __future__ import annotations

import hmac
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator import database
from hub.curator.config import get_settings
from hub.curator.models import (
    Article,
    ArticleRating,
    OutletRating,
    PublishedPost,
    Source,
    post_kind,
)
from hub.curator.ratings.normalise import band_for_score

PREFIX = "/api/export/"
MAX_LIMIT = 500

router = APIRouter()


def token_ok(request: Request) -> bool:
    """Whether the request carries the metrics token. False when none is set."""
    token = get_settings().metrics_api_token.strip()
    sent = request.headers.get("authorization", "")
    return bool(token) and sent.startswith("Bearer ") and hmac.compare_digest(sent[7:].encode(), token.encode())


def refusal(request: Request) -> JSONResponse | None:
    if not get_settings().metrics_api_token.strip():
        return JSONResponse({"detail": "The export is off: METRICS_API_TOKEN is not set."}, status_code=503)
    if not token_ok(request):
        return JSONResponse({"detail": "Wrong or missing token."}, status_code=401)
    return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "+00:00" if value else None


def _hours(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds() / 3600, 2)


def _post(post: PublishedPost, rating: ArticleRating | None, outlets: dict[int, OutletRating]) -> dict[str, Any]:
    article: Article | None = post.article
    source: Source | None = article.source if article else None
    outlet = outlets.get(source.outlet_rating_id) if source and source.outlet_rating_id else None
    score = article.score if article else None
    went_out = post.posted_at or post.scheduled_for or post.approved_at
    return {
        "id": post.id,
        "droplet_post_id": post.droplet_post_id,
        "kind": post_kind(post),  # article (shares the link), summary, commentary
        # A summary's tone key (curator.tones), None otherwise or from before tones.
        "summary_tone": post.tone if post_kind(post) == "summary" else None,
        "status": post.status,
        "approved_at": _iso(post.approved_at),
        "posted_at": _iso(post.posted_at),
        "model_version": post.model_version,
        # The model's draft changed before it went out (here or on the posting app's edit page).
        "edited": bool(post.body and post.text and post.body.strip() != post.text.strip()),
        "article_id": article.id if article else None,
        "story_topic": article.topic.name if article and article.topic else None,
        "story_published_at": _iso(article.published_at) if article else None,
        # From the story's own time (else when it was gathered) to the post going out.
        "hours_to_post": _hours((article.published_at or article.fetched_at) if article else None, went_out),
        "outlet": source.credit if source else None,
        "outlet_provider": outlet.provider if outlet else None,
        "outlet_reliability": outlet.reliability_score if outlet else None,
        "outlet_band": band_for_score(outlet.reliability_score) if outlet else None,
        "outlet_lean": outlet.lean if outlet else None,
        "outlet_lean_score": outlet.lean_score if outlet else None,
        "score": round(score.combined_score, 2) if score else None,
        "relevance": score.relevance if score else None,
        "trend_boost": score.trend_boost if score else None,
        "shelf_life": score.shelf_life if score else None,
        # Your newest rating of the story: None when you have not rated it.
        "rating": None if rating is None else {
            "interest": rating.interest, "factuality": rating.factuality,
            "reasons": list(rating.reasons or []), "rated_at": _iso(rating.created_at),
        },
    }


@router.get(PREFIX + "posts")
async def export_posts(request: Request, after_id: int = 0, limit: int = 200,
                       db: AsyncSession = Depends(database.get_db)):
    """Posts the posting app has (``droplet_post_id`` set), by id. The metrics app reads them all
    each day: a rating can be added long after the post, and there are only hundreds."""
    if (refused := refusal(request)) is not None:
        return refused
    limit = max(1, min(limit, MAX_LIMIT))
    posts = (await db.execute(
        select(PublishedPost)
        .where(PublishedPost.id > after_id, PublishedPost.droplet_post_id.is_not(None))
        .order_by(PublishedPost.id).limit(limit + 1)
    )).unique().scalars().all()
    more = len(posts) > limit
    posts = posts[:limit]
    article_ids = {p.article_id for p in posts if p.article_id}
    newest: dict[int, ArticleRating] = {}
    if article_ids:
        # "Newest" is created_at, then id, everywhere ratings are read.
        for r in (await db.execute(
                select(ArticleRating).where(ArticleRating.article_id.in_(article_ids))
                .order_by(ArticleRating.created_at, ArticleRating.id))).scalars():
            newest[r.article_id] = r
    rating_ids = {p.article.source.outlet_rating_id for p in posts if p.article and p.article.source.outlet_rating_id}
    outlets = {o.id: o for o in (await db.execute(select(OutletRating).where(OutletRating.id.in_(rating_ids)))).scalars()} \
        if rating_ids else {}
    items = [_post(p, newest.get(p.article_id), outlets) for p in posts]
    return {"items": items, "next_after_id": items[-1]["id"] if items else after_id, "more": more}


@router.get(PREFIX + "ping")
async def export_ping(request: Request):
    """For the metrics app's admin page to check the token before saving it."""
    if (refused := refusal(request)) is not None:
        return refused
    return {"ok": True}
