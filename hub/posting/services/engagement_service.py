"""Reading each post's numbers back, and matching the accounts themselves.

**When.** A post's numbers are read 1, 7, 15 and 30 days after it went out
(``CHECKPOINTS``, the operator's choice), then never again: by a month they
have stopped moving. The scheduler's daily refill registers a one-shot job for
every check due within ``JOB_HORIZON`` and also takes any check that is overdue
-- a restart loses in-memory jobs, so the daily pass is what guarantees each one
happens. A check taken late is labelled with the latest checkpoint whose time
has come, so a post first seen at 20 days old gets one "15" reading, not three.
"Refresh now" takes a reading of everything recent, labelled 0.

**Matching.** Once a day each account's own posts from the last
``MATCH_DAYS`` are listed. One that this app did not send becomes a
``published_posts`` row with ``origin = "manual"`` (and is then read like any
other). One the app sent that the listing no longer has is looked up directly,
and only a platform saying "does not exist" counts -- seen on two days at least
``GONE_CONFIRM`` apart, it is marked ``status = "removed"``. A missing listing
entry alone never marks anything: listings page, lag and leave things out.

**Reading never touches posting.** Errors are recorded per platform for the
Results page (often a missing permission, which it names) and the post loop
never sees them. Dry-run rows (``dryrun-`` ids) are skipped. Credentials are
read directly rather than through ``registry.get_adapter``, which would stand a
dry run in for a platform with none.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting import database
from hub.posting.models import (
    AccountSnapshot,
    EngagementSnapshot,
    PostComment,
    PublishedPost,
)
from hub.posting.services import post_kinds, settings_service
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PlatformError, PostGone
from hub.posting.timeutils import utcnow

logger = logging.getLogger(__name__)

CHECKPOINTS = (1, 7, 15, 30)
#: Posts older than the last checkpoint are still read once, up to this age,
#: so a first run fills in the recent past.
BACKFILL_DAYS = 90
MATCH_DAYS = 30
JOB_HORIZON = timedelta(hours=26)
GONE_CONFIRM = timedelta(hours=20)
#: Readings in one pass at most; the rest wait for the next.
MAX_PER_RUN = 300
#: A post the app sent is not looked for in the listing until it is this old:
#: a listing can lag behind a post made a moment ago.
LISTING_LAG = timedelta(hours=2)
REFRESH = 0
#: The most posts of one thread read back in a single reading: each is a call.
MAX_THREAD_READS = 25
NUMBERS = ("likes", "reposts", "replies", "quotes", "views", "saves")

STATUS_KEY = "engagement_status"
DRY_RUN_PREFIX = "dryrun-"


@dataclass
class RunReport:
    taken: int = 0
    gone: int = 0
    removed: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    imported: int = 0
    taken_by: dict[str, int] = field(default_factory=dict)
    #: Posts whose reading failed, per platform. Next to ``taken_by`` it tells
    #: one odd post (Meta refuses some kinds outright) from a broken token.
    failed_by: dict[str, int] = field(default_factory=dict)
    #: Platforms that answered "that post is gone": the token works there.
    reached: set[str] = field(default_factory=set)
    #: Follower counts stored this pass, and what stopped the others. Kept apart
    #: from ``errors``: a follower count that will not read says nothing about
    #: whether the posts' numbers can be.
    followers: dict[str, int] = field(default_factory=dict)
    follower_errors: dict[str, str] = field(default_factory=dict)
    #: Comments stored this pass per platform, and what stopped the others. Kept apart from
    #: ``errors`` too: a missing comments permission says nothing about the numbers.
    comments_by: dict[str, int] = field(default_factory=dict)
    comment_errors: dict[str, str] = field(default_factory=dict)

    def summary(self) -> str:
        parts = [f"{self.taken} reading{'' if self.taken == 1 else 's'}"]
        if self.imported:
            parts.append(f"{self.imported} post{'' if self.imported == 1 else 's'} found made by hand")
        if self.removed:
            parts.append(f"{self.removed} marked removed")
        if self.comments_by:
            n = sum(self.comments_by.values())
            parts.append(f"{n} comment{'' if n == 1 else 's'} read")
        if self.errors:
            parts.append("problems on " + ", ".join(sorted(self.errors)))
        return ", ".join(parts)


# --- When a reading is due -------------------------------------------------------


def due_checkpoint(posted_at: datetime, taken: set[int], now: datetime) -> int | None:
    """The checkpoint to read now, or None.

    The latest one whose time has come, unless a reading at or after it was
    already taken -- so a late first reading covers the ones it missed.
    """
    for checkpoint in reversed(CHECKPOINTS):
        if posted_at + timedelta(days=checkpoint) <= now:
            if any(t >= checkpoint for t in taken if t != REFRESH):
                return None
            return checkpoint
    return None


def next_check_at(posted_at: datetime, taken: set[int], now: datetime) -> datetime | None:
    """When the next reading falls due, if one is still to come."""
    done = max((t for t in taken if t != REFRESH), default=0)
    for checkpoint in CHECKPOINTS:
        when = posted_at + timedelta(days=checkpoint)
        if checkpoint > done and when > now:
            return when
    return None


def trackable_filter(now: datetime):
    return (
        PublishedPost.status == "live",
        PublishedPost.external_id.is_not(None),
        PublishedPost.external_id.not_like(f"{DRY_RUN_PREFIX}%"),
        PublishedPost.posted_at >= now - timedelta(days=BACKFILL_DAYS),
    )


async def _taken(session: AsyncSession, ids: list[int]) -> dict[int, set[int]]:
    out: dict[int, set[int]] = {i: set() for i in ids}
    if not ids:
        return out
    rows = await session.execute(
        select(EngagementSnapshot.published_post_id, EngagementSnapshot.checkpoint).where(
            EngagementSnapshot.published_post_id.in_(ids)
        )
    )
    for post_id, checkpoint in rows.all():
        out[post_id].add(checkpoint)
    return out


async def plan(session: AsyncSession, now: datetime | None = None) -> tuple[list[PublishedPost], list[tuple[int, datetime]]]:
    """What to read now, and what falls due within the horizon (id, when)."""
    now = now or utcnow()
    rows = list((await session.execute(select(PublishedPost).where(*trackable_filter(now)))).scalars())
    taken = await _taken(session, [r.id for r in rows])
    due, later = [], []
    for row in rows:
        if due_checkpoint(row.posted_at, taken[row.id], now) is not None:
            due.append(row)
            continue
        when = next_check_at(row.posted_at, taken[row.id], now)
        if when is not None and when - now <= JOB_HORIZON:
            later.append((row.id, when))
    return due, later


# --- Taking a reading ----------------------------------------------------------------


class _Adapters:
    """One adapter per platform per pass, with real credentials or none."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.cache: dict[str, object | None] = {}

    async def get(self, platform: str):
        if platform not in self.cache:
            cls = registry.ADAPTERS.get(platform)
            adapter = None
            if cls is not None and getattr(cls, "supports_metrics", False):
                candidate = cls(await registry.load_credentials(self.session, platform))
                if candidate.has_credentials():
                    adapter = candidate
            self.cache[platform] = adapter
        return self.cache[platform]


def own_replies(extra: dict | None, *, index: int, count: int) -> int:
    """Replies the author made under post ``index`` of a ``count``-post thread.

    A platform counts every reply to a post, the author's own included, so
    post one's "replies" carries the thread's next post, and a link comment the
    app put under a post is one more. Neither is anyone's engagement. Assumed,
    from how the APIs count, not checked against a real account.
    """
    own = 1 if index < count - 1 else 0
    if index == 0 and str((extra or {}).get("link_comment") or "").startswith("ok"):
        own += 1
    return own


def _total(values: list[int | None]) -> int | None:
    """A sum that is None only when no post reported the number (never a made-up 0)."""
    present = [v for v in values if v is not None]
    return sum(present) if present else None


async def _read_thread(adapter, ids: list[str], head, row_extra: dict | None, report: RunReport, platform: str):
    """The later posts of a thread, read one by one.

    Returns (numbers per post including the head, how many were read). A later
    post that fails or is gone is skipped and the reading stands without it: it
    must never cost the first post's reading. A rate limit stops the rest, since
    asking again would only make it worse.
    """
    found = [head]
    for post_id in ids[1:MAX_THREAD_READS]:
        try:
            found.append(await adapter.fetch_metrics(post_id))
        except PostGone:
            logger.info("%s thread post %s no longer answers", platform, post_id)
        except PlatformError as exc:
            logger.warning("Reading %s thread post %s failed: %s", platform, post_id, exc.message)
            if exc.rate_limited:
                break
        except Exception:
            logger.exception("Reading %s thread post %s failed", platform, post_id)
    return found


async def take_reading(
    session: AsyncSession,
    row: PublishedPost,
    checkpoint: int,
    adapters: _Adapters,
    report: RunReport,
    *,
    now: datetime | None = None,
) -> EngagementSnapshot | None:
    adapter = await adapters.get(row.platform)
    if adapter is None:
        return None
    now = now or utcnow()
    row_id, platform, external_id = row.id, row.platform, row.external_id
    try:
        metrics = await adapter.fetch_metrics(external_id)
    except PostGone:
        report.gone += 1
        report.reached.add(platform)
        logger.info("%s post %s does not answer; it looks deleted", platform, row_id)
        if await seen_gone(session, row, now=now):
            report.removed += 1
        return None
    except PlatformError as exc:
        logger.warning("Reading %s post %s failed: %s", platform, row_id, exc.message)
        await _note_failure(session, row, report, exc.message, now)
        return None
    except Exception as exc:  # a reading must never take the pass down
        logger.exception("Reading %s post %s failed", platform, row_id)
        await _note_failure(session, row, report, f"Unexpected error: {exc}", now)
        return None

    # A thread is one row but several posts; read all of them and keep the first
    # post's own numbers beside the totals.
    ids = [external_id, *post_kinds.thread_ids(row.extra)[1:]] if post_kinds.thread_in_extra(row.extra) else [external_id]
    read = await _read_thread(adapter, ids, metrics, row.extra, report, platform) if len(ids) > 1 else [metrics]
    removed = 0
    per_post = []
    for index, m in enumerate(read):
        numbers = {name: getattr(m, name) for name in NUMBERS}
        if numbers["replies"] is not None:
            own = own_replies(row.extra, index=index, count=len(ids))
            numbers["replies"], gone = max(0, numbers["replies"] - own), min(numbers["replies"], own)
            removed += gone
        per_post.append(numbers)
    totals = {name: _total([n[name] for n in per_post]) for name in NUMBERS}
    extra = {**metrics.extra, **({"missing": metrics.missing} if metrics.missing else {})}
    if removed:
        extra["own_replies"] = removed
    if len(ids) > 1:
        extra.update(head=per_post[0], thread_posts=len(ids), thread_read=f"{len(read)} of {len(ids)}")
    snapshot = EngagementSnapshot(
        published_post_id=row_id,
        platform=platform,
        checkpoint=checkpoint,
        fetched_at=now,
        extra=extra or None,
        **totals,
    )
    session.add(snapshot)
    if any(key in (row.extra or {}) for key in ("gone_seen_at", "read_error")):
        # It answered after all: whatever was seen before was not a deletion,
        # and an earlier failure no longer stands.
        extra = dict(row.extra)
        for key in ("gone_seen_at", "read_error", "read_error_at"):
            extra.pop(key, None)
        row.extra = extra
    await session.commit()
    report.taken += 1
    report.taken_by[platform] = report.taken_by.get(platform, 0) + 1
    if metrics.missing:
        report.errors.setdefault(f"{platform}:missing", metrics.missing)
    await read_comments(session, row_id, platform, external_id, adapter, report, now=now)
    return snapshot


async def read_comments(
    session: AsyncSession, row_id: int, platform: str, external_id: str, adapter, report: RunReport, *, now: datetime
) -> int:
    """The comments under a post, stored or updated; read right after its numbers.

    Only the post itself is asked: for a thread that is its first post, and every platform
    that threads returns the replies at every depth from there (Bluesky's thread, Mastodon's
    context, Threads' conversation), the thread's own later posts among them as ``own``. A
    failure here never touches the reading already stored -- it is noted on the platform
    (``comment_errors``) and on the post (``extra["comments_error"]``).
    """
    if not getattr(adapter, "supports_comments", False):
        return 0
    try:
        found = await adapter.list_comments(external_id)
    except PostGone:
        return 0  # the reading already handled a post that is gone
    except PlatformError as exc:
        return await _note_comment_failure(session, row_id, platform, exc.message, report, now)
    except Exception as exc:  # never the reading's problem
        logger.exception("Reading the comments of %s post %s failed", platform, row_id)
        return await _note_comment_failure(session, row_id, platform, f"Unexpected error: {exc}", report, now)
    try:
        for c in found:
            values = {
                "published_post_id": row_id, "platform": platform, "external_id": c.external_id[:255],
                "parent_external_id": (c.parent_external_id or None) and c.parent_external_id[:255],
                "author_handle": (c.author_handle or None) and str(c.author_handle)[:255],
                "author_name": (c.author_name or None) and str(c.author_name)[:255],
                "text": c.text, "posted_at": c.posted_at, "likes": c.likes, "own": c.own, "fetched_at": now,
            }
            statement = pg_insert(PostComment).values(**values)
            await session.execute(statement.on_conflict_do_update(
                constraint="uq_post_comments_platform_external",
                set_={"text": statement.excluded.text, "likes": statement.excluded.likes,
                      "own": statement.excluded.own, "author_name": statement.excluded.author_name,
                      "fetched_at": statement.excluded.fetched_at,
                      "published_post_id": statement.excluded.published_post_id}))
        row = await session.get(PublishedPost, row_id)
        if row is not None and "comments_error" in (row.extra or {}):
            row.extra = {k: v for k, v in row.extra.items() if k != "comments_error"}
        await session.commit()
    except Exception as exc:
        logger.exception("Storing the comments of %s post %s failed", platform, row_id)
        await session.rollback()
        return await _note_comment_failure(session, row_id, platform, f"Could not store them: {exc}", report, now)
    report.comments_by[platform] = report.comments_by.get(platform, 0) + len(found)
    return len(found)


async def _note_comment_failure(
    session: AsyncSession, row_id: int, platform: str, message: str, report: RunReport, now: datetime
) -> int:
    report.comment_errors[platform] = message
    try:
        row = await session.get(PublishedPost, row_id)
        if row is not None:
            row.extra = {**(row.extra or {}), "comments_error": message[:300]}
            await session.commit()
    except Exception:  # bookkeeping only
        logger.exception("Could not note the failed comments of %s post %s", platform, row_id)
        await session.rollback()
    return 0


async def _note_failure(
    session: AsyncSession, row: PublishedPost, report: RunReport, message: str, now: datetime
) -> None:
    """Keep why this post could not be read on the post itself, for its row on
    the Results page, and count it against its platform."""
    report.errors[row.platform] = message
    report.failed_by[row.platform] = report.failed_by.get(row.platform, 0) + 1
    try:
        row.extra = {**(row.extra or {}), "read_error": message[:300], "read_error_at": now.isoformat()}
        await session.commit()
    except Exception:  # bookkeeping only; the reading already failed
        logger.exception("Could not note the failed reading of %s post %s", row.platform, row.id)
        await session.rollback()


async def seen_gone(session: AsyncSession, row: PublishedPost, *, now: datetime) -> bool:
    """Note a "does not exist"; the second, a day on, marks it removed."""
    extra = dict(row.extra or {})
    first = extra.get("gone_seen_at")
    first_at = datetime.fromisoformat(first) if first else None
    removed = False
    if first_at is None:
        extra["gone_seen_at"] = now.isoformat()
    elif now - first_at >= GONE_CONFIRM:
        row.status = "removed"
        extra["removed_at"] = now.isoformat()
        removed = True
        logger.info("%s post %s is gone from the account; marked removed", row.platform, row.id)
    row.extra = extra
    await session.commit()
    return removed


# --- Matching the accounts ------------------------------------------------------------


async def match_account(
    session: AsyncSession, platform: str, adapters: _Adapters, report: RunReport, *, now: datetime
) -> None:
    adapter = await adapters.get(platform)
    if adapter is None:
        return
    since = now - timedelta(days=MATCH_DAYS)
    try:
        remote = await adapter.list_recent(since)
    except PlatformError as exc:
        report.errors[platform] = exc.message
        return
    except Exception as exc:
        report.errors[platform] = f"Unexpected error: {exc}"
        logger.exception("Listing %s posts failed", platform)
        return

    remote_ids = {r.external_id for r in remote if r.external_id}
    ours = list(
        (
            await session.execute(
                select(PublishedPost).where(
                    PublishedPost.platform == platform,
                    or_(
                        PublishedPost.external_id.in_(remote_ids or {""}),
                        PublishedPost.posted_at >= since,
                    ),
                )
            )
        ).scalars()
    )
    known = {row.external_id for row in ours}
    # Ours, old enough to be listed, and not in the listing: asked about
    # directly below. Read now, as plain values: a rollback in the loop that
    # follows expires every loaded row, and reading one after that is a lazy
    # load with no greenlet to run it in -- which ended the whole daily pass.
    to_confirm = [
        (row.id, row.external_id)
        for row in ours
        if row.status == "live"
        and row.origin == "system"
        and row.external_id
        and not row.external_id.startswith(DRY_RUN_PREFIX)
        and row.external_id not in remote_ids
        and since <= row.posted_at <= now - LISTING_LAG
    ]

    await import_remote(session, platform, remote, known, report, now=now)

    for row_id, external_id in to_confirm:
        try:
            await adapter.fetch_metrics(external_id)
        except PostGone:
            report.gone += 1
            row = await session.get(PublishedPost, row_id)
            if row is not None and await seen_gone(session, row, now=now):
                report.removed += 1
        except Exception as exc:
            logger.info("Could not confirm %s post %s: %s", platform, row_id, exc)


async def import_remote(
    session: AsyncSession, platform: str, remote: list, known: set[str], report: RunReport, *, now: datetime
) -> None:
    """Add each listed post this app does not know as ``origin = "manual"``.

    ``known`` holds the external ids already stored and grows as posts are added.
    """
    for post in remote:
        if not post.external_id or post.external_id in known:
            continue
        # A listing that pages can name a post twice; the second insert was
        # the IntegrityError (and rollback) this guards.
        known.add(post.external_id)
        session.add(
            PublishedPost(
                platform=platform,
                external_id=post.external_id[:500],
                permalink=(post.url or None) and post.url[:1000],
                origin="manual",
                status="live",
                posted_at=post.posted_at or now,
                text_sent=post.text,
            )
        )
        try:
            await session.commit()
            report.imported += 1
        except IntegrityError:
            await session.rollback()  # another pass got there first


# --- The passes -----------------------------------------------------------------------


async def daily(now: datetime | None = None) -> tuple[RunReport, list[tuple[int, datetime]]]:
    """The daily pass: readings that are due, then matching every account.

    Returns what falls due before the next one, for the scheduler to register.
    """
    now = now or utcnow()
    report = RunReport()
    async with database.SessionLocal() as session:
        adapters = _Adapters(session)
        due, _later = await plan(session, now)
        taken = await _taken(session, [r.id for r in due])
        # Ids and times read up front, rows fetched one at a time: a failed
        # commit while noting one reading rolls back and expires every loaded
        # row, and the next one read from this list would raise.
        work = [(row.id, row.posted_at) for row in due[:MAX_PER_RUN]]
        for row_id, posted_at in work:
            checkpoint = due_checkpoint(posted_at, taken[row_id], now)
            if checkpoint is None:
                continue
            try:
                row = await session.get(PublishedPost, row_id)
                if row is not None:
                    await take_reading(session, row, checkpoint, adapters, report, now=now)
            except Exception:
                logger.exception("Reading published post %s failed", row_id)
                await session.rollback()
        for platform, cls in registry.ADAPTERS.items():
            if not getattr(cls, "supports_metrics", False):
                continue
            # One account's trouble must not cost the others their matching,
            # nor the pass its status and the next readings' jobs.
            try:
                await match_account(session, platform, adapters, report, now=now)
            except Exception as exc:
                logger.exception("Matching the %s account failed", platform)
                await session.rollback()
                report.errors.setdefault(platform, f"Unexpected error: {exc}")
        await record_followers(session, adapters, report, now=now)
        # Old posts the history load found (or that were never read) are read a
        # batch a day with what is left of the budget, until none remain.
        from hub.posting.services import history_service

        try:
            await history_service.read_old(session, adapters, report, now=now, limit=max(0, MAX_PER_RUN - report.taken))
        except Exception:
            logger.exception("Reading old posts failed")
            await session.rollback()
        await _record(session, report, now, matched=True)
        _due, later = await plan(session, now)
    logger.info("Engagement pass: %s", report.summary())
    return report, later


async def record_followers(
    session: AsyncSession, adapters: _Adapters, report: RunReport, *, now: datetime | None = None
) -> None:
    """Store today's follower count for every account that reports one.

    One row per platform per UTC day: reading again the same day replaces it,
    so "Refresh now" and the daily pass cannot double up. A platform that does
    not say (None) gets no row, and one that fails never stops the others.
    """
    now = now or utcnow()
    for platform, cls in registry.ADAPTERS.items():
        if not getattr(cls, "supports_metrics", False):
            continue
        try:
            adapter = await adapters.get(platform)
            if adapter is None:
                continue
            count = await adapter.fetch_followers()
            if count is None:
                continue
            row = (
                await session.execute(
                    select(AccountSnapshot).where(
                        AccountSnapshot.platform == platform, AccountSnapshot.day == now.date()
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                session.add(AccountSnapshot(platform=platform, day=now.date(), taken_at=now, followers=count))
            else:
                row.followers, row.taken_at = count, now
            await session.commit()
            report.followers[platform] = count
        except PlatformError as exc:
            await session.rollback()
            report.follower_errors[platform] = exc.message
        except Exception as exc:
            logger.exception("Reading the %s follower count failed", platform)
            await session.rollback()
            report.follower_errors[platform] = f"Unexpected error: {exc}"


async def read_one(published_post_id: int, now: datetime | None = None) -> None:
    """The one-shot job for a post whose checkpoint has come."""
    now = now or utcnow()
    report = RunReport()
    async with database.SessionLocal() as session:
        row = await session.get(PublishedPost, published_post_id)
        if row is None or row.status != "live":
            return
        taken = (await _taken(session, [row.id]))[row.id]
        checkpoint = due_checkpoint(row.posted_at, taken, now)
        if checkpoint is not None:
            await take_reading(session, row, checkpoint, _Adapters(session), report, now=now)
            await _record(session, report, now)


async def refresh(session: AsyncSession, *, days: int = MATCH_DAYS, now: datetime | None = None) -> RunReport:
    """Read everything recent now ("Refresh now"), labelled as a refresh."""
    now = now or utcnow()
    report = RunReport()
    adapters = _Adapters(session)
    rows = list(
        (
            await session.execute(
                select(PublishedPost)
                .where(*trackable_filter(now), PublishedPost.posted_at >= now - timedelta(days=days))
                .order_by(PublishedPost.posted_at.desc())
                .limit(MAX_PER_RUN)
            )
        ).scalars()
    )
    for row in rows:
        await take_reading(session, row, REFRESH, adapters, report, now=now)
    await _record(session, report, now)
    return report


async def refresh_in_background() -> None:
    """The scheduler job behind the Results page's "Refresh now"."""
    try:
        async with database.SessionLocal() as session:
            report = await refresh(session)
        logger.info("Engagement refresh: %s", report.summary())
    except Exception:
        logger.exception("The engagement refresh failed")


async def _record(session: AsyncSession, report: RunReport, now: datetime, *, matched: bool = False) -> None:
    """Per platform: when it last answered, and the last problem, for the page."""
    status = dict(await settings_service._read(session, STATUS_KEY) or {})
    for platform, cls in registry.ADAPTERS.items():
        if not getattr(cls, "supports_metrics", False):
            continue
        entry = dict(status.get(platform) or {})
        error = report.errors.get(platform)
        missing = report.errors.get(f"{platform}:missing")
        answered = report.taken_by.get(platform, 0) > 0 or platform in report.reached
        failed = report.failed_by.get(platform, 0)
        if error and answered and failed:
            # Others on this account were read, so the token works: it is
            # those posts, and the page says how many rather than blaming it.
            entry["error"] = (
                f"{failed} post{'' if failed == 1 else 's'} could not be read (the others were); "
                f"marked on their rows below. {platform_name(platform)} said: {error}"
            )[:400]
            entry["error_at"] = now.isoformat()
        elif error:
            entry["error"] = error[:300]
            entry["error_at"] = now.isoformat()
        elif answered or matched:
            entry.pop("error", None)
        if missing:
            entry["missing"] = missing
        elif answered:
            entry.pop("missing", None)
        if platform in report.comment_errors:
            entry["comments_error"] = report.comment_errors[platform][:300]
        elif platform in report.comments_by:
            entry.pop("comments_error", None)
        if platform in report.comments_by:
            entry["comments_read_at"] = now.isoformat()
        if matched:
            if platform in report.follower_errors:
                entry["followers_error"] = report.follower_errors[platform][:300]
            elif platform in report.followers:
                entry.pop("followers_error", None)
        entry["checked_at"] = now.isoformat()
        if matched:
            entry["matched_at"] = now.isoformat()
        status[platform] = entry
    await settings_service._write(session, STATUS_KEY, status)


def platform_name(platform: str) -> str:
    cls = registry.ADAPTERS.get(platform)
    return cls.display_name if cls is not None else platform


async def platform_status(session: AsyncSession) -> dict[str, dict]:
    return dict(await settings_service._read(session, STATUS_KEY) or {})
