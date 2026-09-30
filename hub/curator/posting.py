"""From an approved draft to a post on the droplet, and back to its outcome.

Sending always goes: wake the droplet, wait ``DROPLET_WAKE_SECONDS``, submit.
Several posts sent together share one wake. What happens to a post depends on
what went wrong, if anything:

- the droplet took it: ``queued``, with its id there, and ``sync`` later
  reads how each platform went;
- the droplet refused it (too long for a platform, no credentials there): back
  to ``draft``, with each platform's reason, for the operator to edit;
- the droplet could not be reached: ``approved``, waiting -- the next cycle
  sends it again, with the same idempotency key, so a hand-off that did arrive
  the first time cannot post twice.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from curator.droplet import DropletClient, DropletRejected, DropletUnavailable
from curator.models import ArticleRating, PublishedPost
from curator.timeutils import utcnow

logger = logging.getLogger(__name__)

#: The droplet's post statuses, as the curator records them.
_DROPLET_STATUS = {
    "pending": "queued",
    "processing": "queued",
    "posted": "posted",
    "partial": "partial",
    "failed": "failed",
    "cancelled": "cancelled",
    "skipped": "skipped",
}
#: A post stuck in ``sending`` this long was interrupted (the page or PC was
#: closed mid-send); the next sync sends it again.
STALE_SENDING = timedelta(minutes=10)
#: After a hand-off, how often and how many times to ask how it went. The
#: droplet posts within a second or two of accepting; this catches the result
#: without waiting for the next cycle.
FOLLOW_UP_POLLS = 3
FOLLOW_UP_SECONDS = 5.0
MAX_TAGS = 5


class EditRejected(ValueError):
    pass


def payload_for(post: PublishedPost) -> dict[str, Any]:
    """What the droplet's POST /api/curator/posts takes for this post."""
    article = post.article
    if article is None:
        raise EditRejected("The article this post was about has been pruned.")
    return {
        "idempotency_key": post.idempotency_key,
        "text": (post.text or "").strip(),
        "link": article.url,
        "headline": post.headline or article.title[:280],
        "hashtags": list(post.hashtags or []),
        "topic": post.topic or None,
        "platforms": dict(post.platforms or {}),
        "source": article.source.credit,
    }


def parse_hashtags(raw: str) -> list[str]:
    """ "#Economy, FederalReserve #Fed" -> ["Economy", "FederalReserve", "Fed"]."""
    tags: list[str] = []
    for part in (raw or "").replace(",", " ").split():
        tag = "".join(ch for ch in part.lstrip("#") if ch.isalnum() or ch == "_")
        if tag and tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
    return tags[:MAX_TAGS]


def apply_edits(
    post: PublishedPost,
    *,
    text: str,
    hashtags: str,
    topic: str,
    platforms: list[str],
    link_placement: dict[str, str],
) -> None:
    """The operator's edits, validated. Raises EditRejected."""
    text = (text or "").strip()
    if not text:
        raise EditRejected("The post needs some text.")
    if not platforms:
        raise EditRejected("Choose at least one platform.")
    post.text = text[:5_000]
    post.hashtags = parse_hashtags(hashtags)
    post.topic = (topic or "").strip()[:100] or None
    post.platforms = {
        name: ({"link_placement": link_placement[name]} if name in link_placement else {})
        for name in platforms
    }


# --- sending -------------------------------------------------------------------


@dataclass
class SendReport:
    queued: list[int] = field(default_factory=list)
    refused: list[int] = field(default_factory=list)
    waiting: list[int] = field(default_factory=list)
    error: str | None = None


async def send_posts(
    maker: async_sessionmaker[AsyncSession],
    client: DropletClient,
    post_ids: list[int],
    *,
    follow_up: bool = True,
) -> SendReport:
    """Wake the droplet once, then hand over each post in turn."""
    report = SendReport()
    if not post_ids:
        return report

    try:
        await client.wake_and_wait()
    except DropletUnavailable as exc:
        report.error = str(exc)
        async with maker() as session:
            for post_id in post_ids:
                await _wait_for_droplet(session, post_id, str(exc))
        report.waiting.extend(post_ids)
        return report

    for index, post_id in enumerate(post_ids):
        async with maker() as session:
            post = await session.get(PublishedPost, post_id)
            if post is None or post.status not in ("sending", "approved"):
                continue
            try:
                payload = payload_for(post)
                submitted = await client.submit(payload)
            except EditRejected as exc:
                post.status, post.last_error = "draft", str(exc)
                await session.commit()
                report.refused.append(post_id)
                continue
            except DropletRejected as exc:
                post.status = "draft"
                post.last_error = "; ".join(exc.reasons())[:2_000]
                post.results = {"check": exc.platforms}
                await session.commit()
                report.refused.append(post_id)
                continue
            except DropletUnavailable as exc:
                # It went away mid-batch: this post and the rest wait.
                report.error = str(exc)
                for later in post_ids[index:]:
                    await _wait_for_droplet(session, later, str(exc))
                report.waiting.extend(post_ids[index:])
                break
            post.status = "queued"
            post.droplet_post_id = submitted.droplet_post_id
            post.last_error = None
            post.results = {"check": submitted.platforms}
            await session.commit()
            report.queued.append(post_id)

    if follow_up and report.queued:
        for _ in range(FOLLOW_UP_POLLS):
            await client.sleep(FOLLOW_UP_SECONDS)
            async with maker() as session:
                still = await refresh_statuses(session, client)
            if not still:
                break
    return report


async def _wait_for_droplet(session: AsyncSession, post_id: int, reason: str) -> None:
    post = await session.get(PublishedPost, post_id)
    if post is not None and post.status in ("sending", "approved"):
        post.status = "approved"
        post.last_error = f"Waiting for the droplet: {reason}"[:2_000]
        await session.commit()


async def refresh_statuses(session: AsyncSession, client: DropletClient) -> int:
    """Read back queued posts' outcomes. Returns how many are still queued."""
    queued = list(
        (
            await session.scalars(
                select(PublishedPost).where(
                    PublishedPost.status == "queued",
                    PublishedPost.droplet_post_id.is_not(None),
                )
            )
        ).all()
    )
    if not queued:
        return 0
    by_droplet_id = {post.droplet_post_id: post for post in queued}
    for remote in await client.statuses(list(by_droplet_id)):
        post = by_droplet_id.get(remote.get("id"))
        if post is None:
            continue
        post.status = _DROPLET_STATUS.get(str(remote.get("status")), "queued")
        post.results = {**(post.results or {}), "platforms": remote.get("platforms") or {}}
        if remote.get("posted_at"):
            post.posted_at = _parse_time(remote["posted_at"])
        if post.status in ("failed", "partial", "skipped"):
            post.last_error = remote.get("error") or post.last_error
    await session.commit()
    return sum(1 for post in queued if post.status == "queued")


@dataclass
class SyncReport:
    sent: SendReport | None = None
    still_queued: int = 0
    error: str | None = None


async def sync(
    maker: async_sessionmaker[AsyncSession], client: DropletClient, *, now: datetime | None = None
) -> SyncReport:
    """Send what is waiting, then read back what is queued."""
    now = now or utcnow()
    report = SyncReport()
    async with maker() as session:
        waiting = list(
            (
                await session.scalars(
                    select(PublishedPost.id).where(
                        (PublishedPost.status == "approved")
                        | (
                            (PublishedPost.status == "sending")
                            & (PublishedPost.approved_at < now - STALE_SENDING)
                        )
                    )
                    .order_by(PublishedPost.approved_at, PublishedPost.id)
                )
            ).all()
        )
    if waiting:
        # With the follow-up: the droplet posts within seconds of accepting,
        # and a cycle that reported "still posting" would leave the outcome
        # unread for an hour.
        report.sent = await send_posts(maker, client, waiting)
    try:
        async with maker() as session:
            report.still_queued = await refresh_statuses(session, client)
    except DropletUnavailable as exc:
        report.error = str(exc)
    return report


# --- the operator's other decisions --------------------------------------------


async def reject(
    session: AsyncSession, post: PublishedPost, reason: str, *, not_newsworthy: bool
) -> None:
    """Turn a draft down. Optionally also count it as a low rating of the story.

    Only when asked: rejecting a *draft* can mean the wording was off, which
    says nothing about whether the story was worth reading.
    """
    reason = (reason or "").strip()[:2_000]
    post.status = "rejected"
    post.rejection_reason = reason or None
    if not_newsworthy and post.article_id is not None:
        latest = await session.scalar(
            select(ArticleRating)
            .where(ArticleRating.article_id == post.article_id)
            .order_by(ArticleRating.created_at.desc())
            .limit(1)
        )
        session.add(
            ArticleRating(
                article_id=post.article_id,
                interest=2,
                factuality=latest.factuality if latest else 3,
                feedback_text=f"Not worth posting: {reason}" if reason else "Not worth posting.",
                model_version=post.model_version,
                created_at=utcnow(),
            )
        )
    await session.commit()


async def cancel(session: AsyncSession, client: DropletClient, post: PublishedPost) -> None:
    """Withdraw a post. On the droplet too, if it is queued there."""
    if post.status == "queued" and post.droplet_post_id:
        await client.cancel(post.droplet_post_id)
    post.status = "cancelled"
    await session.commit()


def _parse_time(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


async def wait_for(tasks: set[asyncio.Task]) -> None:
    """For tests and shutdown: let background sends finish."""
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
