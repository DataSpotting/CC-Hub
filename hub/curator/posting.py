"""From an approved draft to a post on the droplet, and back to its outcome.

Sending always goes: wake the droplet, wait ``DROPLET_WAKE_SECONDS``, submit.
Several posts sent together share one wake. What happens to a post depends on
what went wrong, if anything:

- the droplet took it: ``queued``, with its id there, and ``sync`` later
  reads how each platform went -- or ``scheduled``, when the operator picked a
  later time: the droplet holds it and posts it then, whether or not this PC
  is on;
- the droplet refused it (too long for a platform, no credentials there): back
  to ``draft``, with each platform's reason, for the operator to edit;
- the droplet could not be reached: ``approved``, waiting -- the next cycle
  sends it again, with the same idempotency key, so a hand-off that did arrive
  the first time cannot post twice.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hub.curator import links, media, private, threads
from hub.curator.articles import RatingRejected, reasons_from
from hub.curator.droplet import DropletClient, DropletRejected, DropletUnavailable
from hub.curator.models import LIVE_STATUSES as ON_DROPLET
from hub.curator.models import Article, ArticleRating, PublishedPost, post_kind, post_link
from hub.curator.timeutils import to_naive_utc, utcnow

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
#: The droplet takes "now" to mean within the next minute; a scheduled time has
#: to clear that, or the post would simply go out at once.
MIN_LEAD = timedelta(minutes=1)
#: The droplet refuses anything further out than a year.
MAX_AHEAD = timedelta(days=366)
#: A post stuck in ``sending`` this long was interrupted (the page or PC was
#: closed mid-send); the next sync sends it again.
STALE_SENDING = timedelta(minutes=10)
INSTAGRAM_NEEDS_PHOTO = "Instagram only takes posts with a photo: add one, or untick Instagram."
NEEDS_RATING = ("Rate the story before sending a post that does not link to it: "
                "the rating is what ties your own words to the story.")
#: After a hand-off, how often and how many times to ask how it went. The
#: droplet posts within a second or two of accepting; this catches the result
#: without waiting for the next cycle.
FOLLOW_UP_POLLS = 3
FOLLOW_UP_SECONDS = 5.0
MAX_TAGS = 5
#: Droplet ids asked about in one status request, so the query string stays short.
STATUS_BATCH = 200
ONE_ARTICLE_POST = ("This story already has a post sharing it; keep this one a "
                    "summary or commentary.")


class EditRejected(ValueError):
    pass


def check_schedule_time(when: datetime | None, now: datetime | None = None) -> datetime:
    """A time the operator picked, checked before anything is sent. Raises EditRejected."""
    now = now or utcnow()
    if when is None:
        raise EditRejected("Pick a date and time.")
    if when < now + MIN_LEAD:
        raise EditRejected("That time has already passed -- pick one at least a minute ahead.")
    if when > now + MAX_AHEAD:
        raise EditRejected("That is more than a year away.")
    return when


def status_for(post: PublishedPost, now: datetime | None = None) -> str:
    """``scheduled`` while the post's time is still ahead, else ``queued``."""
    if post.scheduled_for is not None and post.scheduled_for > (now or utcnow()):
        return "scheduled"
    return "queued"


def _iso_utc(dt: datetime) -> str:
    return dt.replace(tzinfo=UTC).isoformat()


def payload_for(post: PublishedPost) -> dict[str, Any]:
    """What the droplet's POST /api/curator/posts takes for this post."""
    from hub.curator import ab  # here: curator.ab imports this module

    article = post.article
    if article is None:
        raise EditRejected("The article this post was about has been pruned.")
    # Only an article post sends the link; a summary or commentary is the
    # operator's own words, tied to the story here but not linking to it.
    link = post_link(post) if post_kind(post) == "article" else None
    if link and links.is_google_news(link):
        raise EditRejected(links.NEEDS_LINK_NOTE)
    if "instagram" in (post.platforms or {}) and not post.images:
        raise EditRejected(INSTAGRAM_NEEDS_PHOTO)
    parts = threads.parts_of(post.text)
    shape = threads.settings_of(post)
    return {
        "idempotency_key": post.idempotency_key,
        "text": threads.plain(post.text),
        "link": link,
        "headline": post.headline or article.title[:280],
        "hashtags": list(post.hashtags or []),
        "topic": post.topic or None,
        "platforms": dict(post.platforms or {}),
        "source": article.source.credit,
        # Sent with an offset, so the droplet cannot read it as its own zone.
        "scheduled_time": _iso_utc(post.scheduled_for) if post.scheduled_for else None,
        **({"images": media.media_ids(post)} if post.images else {}),
        # A thread where a platform threads; an older droplet ignores these
        # and judges the joined text as one post.
        **({"links": list(post.extra_links)} if post.extra_links else {}),
        **({"thread": parts} if parts else {}),
        **({"thread_meta": [_droplet_meta(m) for m in settings]} if (settings := threads.part_settings(post.text)) else {}),
        **({"auto_thread": True} if shape["auto"] and not parts else {}),
        **({"thread_numbered": True} if shape["numbered"] else {}),
        **({"thread_link": "last"} if link and shape["link"] == "last" else {}),
        # A summary's tone (curator.tones): the posting app keeps it for the metrics app.
        **({"summary_tone": post.tone} if post_kind(post) == "summary" and post.tone else {}),
        # One version of an A/B test: the posting app files it into the test named by ref.
        **({"ab": ab_note} if (ab_note := ab.handoff(post)) else {}),
    }


def _droplet_meta(own: dict) -> dict:
    """One post's settings as the droplet's ``thread_meta`` names them."""
    return {key: own[key] for key in ("images", "hashtags", "topic") if own.get(key)}


async def upload_images(session: AsyncSession, client: DropletClient, post: PublishedPost) -> None:
    """Upload each photo the droplet does not have yet, keeping its id at once.

    Committed photo by photo: if the third upload fails, the first two are
    not sent again next time.
    """
    for entry in media.images_of(post):
        if entry.get("media_id"):
            continue
        name = str(entry.get("file") or "")
        path = media.path_of(name)
        if path is None:
            raise EditRejected(f"The photo {name} is missing from {media.media_dir()}; "
                               "remove it and add it again.")
        media_id = await client.upload_media(path, media.CONTENT_TYPES[path.suffix])
        entries = media.images_of(post)
        for stored in entries:
            if stored.get("file") == name:
                stored["media_id"] = media_id
        post.images = entries
        await session.commit()


async def with_images(session: AsyncSession, client: DropletClient, post: PublishedPost, call):
    """``call(payload)`` once the post's photos are on the droplet.

    The droplet clears uploads no post refers to, so a photo uploaded long
    ago may be gone by the hand-off; it says which, and those go up again,
    once.
    """
    for attempt in (1, 2):
        await upload_images(session, client, post)
        try:
            return await call(payload_for(post))
        except DropletRejected as exc:
            if attempt == 2 or not exc.unknown_images:
                raise
            media.forget_uploads(post, exc.unknown_images)
            await session.commit()
    raise AssertionError("unreachable")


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
    """The operator's edits, validated. Raises EditRejected.

    The words are applied before the platforms are checked, so a refusal that
    is kept as a draft (Approve, Schedule) still keeps what was typed.
    """
    text = threads.normalise(text).strip()
    if not text:
        raise EditRejected("The post needs some text.")
    post.text = text[:5_000]
    post.hashtags = parse_hashtags(hashtags)
    post.topic = (topic or "").strip()[:100] or None
    if not platforms:
        raise EditRejected("Choose at least one platform.")
    post.platforms = {
        name: ({"link_placement": link_placement[name]} if name in link_placement else {})
        for name in platforms
    }


async def article_post_for(
    session: AsyncSession, article_id: int | None, *, besides: int | None = None
) -> int | None:
    """The id of the story's post that shares its link, if it has one.

    One per story: summaries and commentary can be as many as wanted, but two
    posts linking the same story would post it twice.
    """
    if article_id is None:
        return None
    query = select(PublishedPost.id).where(
        PublishedPost.article_id == article_id,
        or_(PublishedPost.kind.is_(None), PublishedPost.kind == "article"),
    )
    if besides is not None:
        query = query.where(PublishedPost.id != besides)
    return await session.scalar(query.limit(1))


async def check_kind(session: AsyncSession, post: PublishedPost, kind: str) -> None:
    """Refuse turning a post into the story's second article post. Raises EditRejected."""
    if kind == "article" and post_kind(post) != "article" and await article_post_for(
        session, post.article_id, besides=post.id
    ):
        raise EditRejected(ONE_ARTICLE_POST)


async def ensure_not_private(session: AsyncSession, post: PublishedPost) -> None:
    """Refuse a post about an email item, however it came to exist. Raises EditRejected."""
    if post.article_id is None:
        return
    try:
        private.refuse(await session.get(Article, post.article_id))
    except private.PrivateArticle as exc:
        raise EditRejected(str(exc)) from None


async def check_ready_to_send(session: AsyncSession, post: PublishedPost) -> None:
    """What only the operator can fix before a post goes. Raises EditRejected.

    A summary or commentary sends no link, so the rating is the one record of
    what the operator made of the story behind it (their ask): it is required.
    """
    await ensure_not_private(session, post)
    if post_kind(post) != "article" and post.article_id is not None:
        rated = await session.scalar(
            select(ArticleRating.id).where(ArticleRating.article_id == post.article_id).limit(1)
        )
        if rated is None:
            raise EditRejected(NEEDS_RATING)
    if "instagram" in (post.platforms or {}) and not post.images:
        raise EditRejected(INSTAGRAM_NEEDS_PHOTO)
    link_count = (1 if post_kind(post) == "article" else 0) + len(post.extra_links or [])
    problems = threads.marker_problems(post.text, link_count, post.platforms, len(post.images or []))
    if problems:
        raise EditRejected(" ".join(problems))


# --- sending -------------------------------------------------------------------


@dataclass
class SendReport:
    #: Handed over: to go out now, or at its scheduled time.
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
    now: datetime | None = None,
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
                await ensure_not_private(session, post)
                submitted = await with_images(session, client, post, client.submit)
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
            post.status = status_for(post, now)
            post.droplet_post_id = submitted.droplet_post_id
            post.last_error = None
            post.results = {"check": submitted.platforms}
            await session.commit()
            report.queued.append(post_id)

    # Only worth waiting for a post that is going out now.
    if follow_up and report.queued and await _any_queued(maker, report.queued):
        for _ in range(FOLLOW_UP_POLLS):
            await client.sleep(FOLLOW_UP_SECONDS)
            async with maker() as session:
                still = await refresh_statuses(session, client)
            if not still:
                break
    return report


async def _any_queued(maker: async_sessionmaker[AsyncSession], post_ids: list[int]) -> bool:
    async with maker() as session:
        found = await session.scalar(
            select(PublishedPost.id)
            .where(PublishedPost.id.in_(post_ids), PublishedPost.status == "queued")
            .limit(1)
        )
    return found is not None


async def _wait_for_droplet(session: AsyncSession, post_id: int, reason: str) -> None:
    post = await session.get(PublishedPost, post_id)
    if post is not None and post.status in ("sending", "approved"):
        post.status = "approved"
        post.last_error = f"Waiting for the droplet: {reason}"[:2_000]
        await session.commit()


async def refresh_statuses(
    session: AsyncSession, client: DropletClient, *, now: datetime | None = None
) -> int:
    """Read back the outcomes of posts on the droplet.

    Returns how many are still going out now (``queued``); a post whose time
    is still ahead is not waited for.
    """
    now = now or utcnow()
    waiting = list(
        (
            await session.scalars(
                select(PublishedPost).where(
                    PublishedPost.status.in_(ON_DROPLET),
                    PublishedPost.droplet_post_id.is_not(None),
                )
            )
        ).all()
    )
    if not waiting:
        return 0
    by_droplet_id = {post.droplet_post_id: post for post in waiting}
    ids = list(by_droplet_id)
    answers = []
    for start in range(0, len(ids), STATUS_BATCH):
        answers += await client.statuses(ids[start : start + STATUS_BATCH])
    for remote in answers:
        post = by_droplet_id.get(remote.get("id"))
        if post is None:
            continue
        # The droplet's time wins: it is the one that will act on it.
        if remote.get("scheduled_time"):
            post.scheduled_for = _parse_time(remote["scheduled_time"]) or post.scheduled_for
        status = _DROPLET_STATUS.get(str(remote.get("status")), "queued")
        post.status = status_for(post, now) if status == "queued" else status
        post.results = {**(post.results or {}), "platforms": remote.get("platforms") or {}}
        _take_droplet_edit(post, remote.get("content"))
        if remote.get("posted_at"):
            post.posted_at = _parse_time(remote["posted_at"])
        if post.status in ("failed", "partial", "skipped"):
            post.last_error = remote.get("error") or post.last_error
    await session.commit()
    return sum(1 for post in waiting if post.status == "queued")


def _take_droplet_edit(post: PublishedPost, content: dict[str, Any] | None) -> None:
    """Keep the wording the operator gave the post on the droplet.

    The droplet's edit page can change a curator post's text, title and
    platforms after it was handed over; ``edited_at`` says it did. That edit
    replaces ``text`` -- the approved wording later drafts learn from
    (``drafting.approved_examples``) -- because it is what went out, in the
    operator's own words. ``body`` keeps the model's first draft.
    Without ``edited_at`` nothing is taken: the droplet's copy is then only
    this post's own text read back, and normalising it here would gain nothing.
    """
    if not content or not content.get("edited_at"):
        return
    if content.get("thread"):
        # Kept as the split marks the draft box uses, so a split changed on
        # the droplet is kept too.
        post.text = threads.with_marks(content["thread"], content.get("thread_meta"))
    elif content.get("text"):
        post.text = content["text"]
    if "headline" in content:
        post.headline = content.get("headline") or None
    if content.get("platforms"):
        post.platforms = dict(content["platforms"])
    post.results = {**(post.results or {}), "edited_on_droplet": content["edited_at"]}


#: How long after it went out a post's numbers are still read back: the
#: droplet takes its last reading at 30 days.
ENGAGEMENT_DAYS = 35
ENGAGEMENT_METRICS = ("likes", "reposts", "replies", "quotes", "views", "saves")


async def refresh_engagement(
    session: AsyncSession, client: DropletClient, *, now: datetime | None = None
) -> int:
    """Copy each recent post's numbers from the droplet into ``metrics``.

    The droplet reads them 1, 7, 15 and 30 days after a post went out; this
    keeps every reading, per platform, for good -- the training data Phase 3
    was for. Returns how many posts changed. A droplet too old to report
    numbers answers without them, and nothing is written.
    """
    now = now or utcnow()
    posts = list(
        (
            await session.scalars(
                select(PublishedPost).where(
                    PublishedPost.status.in_(("posted", "partial")),
                    PublishedPost.droplet_post_id.is_not(None),
                    (PublishedPost.posted_at.is_(None))
                    | (PublishedPost.posted_at >= now - timedelta(days=ENGAGEMENT_DAYS)),
                )
            )
        ).all()
    )
    changed = 0
    for start in range(0, len(posts), STATUS_BATCH):
        batch = {post.droplet_post_id: post for post in posts[start : start + STATUS_BATCH]}
        for remote in await client.statuses(list(batch)):
            post = batch.get(remote.get("id"))
            if post is None:
                continue
            fresh = {}
            for platform, entry in (remote.get("platforms") or {}).items():
                if not isinstance(entry, dict) or "engagement" not in entry:
                    continue
                readings = [
                    {
                        "checkpoint": r.get("checkpoint"),
                        "fetched_at": r.get("fetched_at"),
                        **{m: r.get(m) for m in ENGAGEMENT_METRICS},
                    }
                    for r in entry.get("engagement") or []
                    if isinstance(r, dict)
                ]
                fresh[platform] = {"live": entry.get("live", True), "readings": readings}
            merged = _merge_metrics(post.metrics, fresh)
            if fresh and merged != (post.metrics or {}):
                post.metrics = merged
                post.metrics_updated_at = now
                changed += 1
    await session.commit()
    return changed


def _merge_metrics(stored: dict | None, fresh: dict) -> dict:
    """``fresh`` laid over what is stored, never losing a reading.

    A platform left out of this answer keeps its numbers, and within a platform
    a checkpoint the droplet no longer lists stays: they are kept for good, and
    one answer that lacks them (a platform whose read failed) must not erase them.
    """
    merged = {name: dict(entry) for name, entry in (stored or {}).items() if isinstance(entry, dict)}
    for platform, entry in fresh.items():
        new = entry["readings"]
        seen = {r.get("checkpoint") for r in new}
        kept = [r for r in (merged.get(platform) or {}).get("readings") or []
                if isinstance(r, dict) and r.get("checkpoint") not in seen]
        readings = sorted([*kept, *new], key=lambda r: (r.get("checkpoint") is None, r.get("checkpoint") or 0))
        merged[platform] = {"live": entry["live"], "readings": readings}
    return merged


def latest_reading(post: PublishedPost, platform: str) -> dict | None:
    """The newest reading of one platform's numbers, for the Posts page."""
    readings = ((post.metrics or {}).get(platform) or {}).get("readings") or []
    return readings[-1] if readings else None


@dataclass
class SyncReport:
    sent: SendReport | None = None
    still_queued: int = 0
    error: str | None = None
    engagement_updated: int = 0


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
                    .order_by(PublishedPost.approved_at.asc().nulls_first(), PublishedPost.id)
                )
            ).all()
        )
    if waiting:
        # With the follow-up: the droplet posts within seconds of accepting,
        # and a cycle that reported "still posting" would leave the outcome
        # unread for an hour.
        report.sent = await send_posts(maker, client, waiting, now=now)
    try:
        async with maker() as session:
            report.still_queued = await refresh_statuses(session, client, now=now)
        async with maker() as session:
            report.engagement_updated = await refresh_engagement(session, client, now=now)
    except DropletUnavailable as exc:
        report.error = str(exc)
    return report


# --- the operator's other decisions --------------------------------------------


async def reject(
    session: AsyncSession,
    post: PublishedPost,
    reason: str,
    *,
    not_newsworthy: bool,
    reasons=None,
) -> None:
    """Turn a draft down. Optionally also count it as a low rating of the story.

    Only when asked: rejecting a *draft* can mean the wording was off, which
    says nothing about whether the story was worth reading. ``reasons`` are the
    picks from RATING_REASONS for that low rating, the same list as on a rating.
    """
    reason = (reason or "").strip()[:2_000]
    picked = reasons_from(reasons)
    if picked and not not_newsworthy:
        # Reasons belong to a rating, and without the tick there is none: refuse
        # rather than drop what the operator picked.
        raise RatingRejected(
            "Those reasons are recorded with a low rating: tick \"The story isn't "
            "worth posting\" too, or untick them."
        )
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
                reasons=picked or None,
                model_version=post.model_version,
                created_at=utcnow(),
            )
        )
    await session.commit()


async def reschedule(
    session: AsyncSession,
    client: DropletClient,
    post: PublishedPost,
    when: datetime,
    *,
    now: datetime | None = None,
) -> None:
    """Move a scheduled post. The droplet first: it is the one that will post it.

    Raises EditRejected for a bad time, DropletRejected when the droplet will
    not move it (it has started sending), DropletUnavailable when it cannot be
    reached -- in every case nothing changes here.
    """
    if post.status != "scheduled" or not post.droplet_post_id:
        raise EditRejected("Only a scheduled post can be moved.")
    when = check_schedule_time(when, now)
    confirmed = await client.reschedule(post.droplet_post_id, _iso_utc(when))
    post.scheduled_for = _parse_time(confirmed) if confirmed else when
    post.status = status_for(post, now)
    post.last_error = None
    await session.commit()


async def cancel(session: AsyncSession, client: DropletClient, post: PublishedPost) -> None:
    """Withdraw a post. On the droplet too, if it is there.

    A scheduled post comes back to Drafts, so it can be edited and approved
    again -- with a new idempotency key, because the old one now names a
    cancelled post on the droplet, and sending it again would only hand that
    back.
    """
    if post.status in ON_DROPLET and post.droplet_post_id:
        await client.cancel(post.droplet_post_id)
    if post.status == "scheduled":
        post.status = "draft"
        post.idempotency_key = uuid.uuid4().hex
        post.droplet_post_id = None
        post.scheduled_for = None
        post.approved_at = None
        post.results = None
        post.last_error = None
    else:
        post.status = "cancelled"
    await session.commit()


def _parse_time(raw: str) -> datetime | None:
    """The droplet's ISO time as naive UTC; an offset is converted, not dropped."""
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return to_naive_utc(parsed)


async def wait_for(tasks: set[asyncio.Task]) -> None:
    """For tests and shutdown: let background sends finish."""
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
