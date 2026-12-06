"""Send a scheduled post to its platforms and record exactly what happened.

One post_log row per platform per attempt. The parent row's status is derived
from those rows, so a post that reached Bluesky but failed on Reddit is
recorded as 'partial' rather than being flattened into a success or a failure.

Retries re-attempt only the platforms that have not yet succeeded, so a retry
can never double-post to a platform that already accepted the content.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import weakref
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.models import AuthorImage, PostLog, PublishedPost, Quote, ScheduledPost
from hub.posting.services import hashtags, r2, thread_split
from hub.posting.services.content_builder import (
    ContentUnavailable,
    build_content,
    copy_variants,
)
from hub.posting.services.hashtags import fit_hashtags
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PlatformError, PostContent, PostResult
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.timeutils import utcnow
from hub.posting.uploads import discard

logger = logging.getLogger(__name__)

#: Backoff before each retry. Index is the retry number, capped at the last.
RETRY_BACKOFF_MINUTES = (5, 20, 60)
#: Waits before re-trying one reply of a thread that failed with a retryable
#: error. Short on purpose: the rest of the thread is waiting behind it.
THREAD_REPLY_DELAYS = (2.0, 5.0)

#: One post at a time, across every caller.
#:
#: Selecting a quote and marking it used are separated by the whole send: the
#: counters only advance once a platform has accepted the post, so two runs
#: that overlap both read the same least-recently-used row and send it twice.
#: That is not a rare interleaving -- register() gives every overdue post the
#: same run time, so a droplet that was down comes back and fires its whole
#: backlog inside one second.
#:
#: Held here rather than in the scheduler because post_now on Compose and the
#: Retry button call execute_post straight from a request handler, which the
#: scheduler never sees. The app posts a handful of times a day on one vCPU
#: and runs one worker by design, so serialising costs nothing real -- but it
#: only holds within a process: a second one firing posts would need the
#: reservation to live in the database.
#:
#: One lock per event loop, not one module-level lock. asyncio.Lock binds
#: itself to the first loop that has to *wait* on it and raises on every other
#: one, so a single shared lock works until the moment it is contended twice
#: in one process under different loops -- which is every test after the first,
#: since each gets its own loop. The app runs one loop for the life of the
#: process, so this resolves to one lock there.
_send_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _send_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _send_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _send_locks[loop] = lock
    return lock


def normalise_platforms(raw: Any) -> dict[str, dict]:
    """Accept either shape and return the per-platform options mapping.

    ``["bluesky", "reddit"]`` and
    ``{"bluesky": {}, "reddit": {"subreddit": "quotes"}}`` both normalise to
    the latter, so older rows and hand-written JSON keep working.
    """
    if not raw:
        return {}

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            logger.error("Could not parse platforms JSON: %r", raw)
            return {}

    if isinstance(raw, list):
        return {str(name): {} for name in raw}

    if isinstance(raw, dict):
        return {
            str(name): (options if isinstance(options, dict) else {})
            for name, options in raw.items()
        }

    logger.error("Unexpected platforms value: %r", raw)
    return {}


@dataclass
class PlatformOutcome:
    platform: str
    ok: bool
    external_id: str | None = None
    url: str | None = None
    error: str | None = None
    retryable: bool = False
    log_status: str = "success"


@dataclass
class PostOutcome:
    status: str
    results: list[PlatformOutcome] = field(default_factory=list)
    message: str | None = None
    #: When the retry will run, for the caller that re-registers its job.
    retry_scheduled_for: datetime | None = None

    @property
    def succeeded(self) -> list[str]:
        return [r.platform for r in self.results if r.ok]

    @property
    def failed(self) -> list[str]:
        return [r.platform for r in self.results if not r.ok]


async def _record_success(
    session: AsyncSession, log: PostLog, published: PublishedPost | None
) -> None:
    """Persist a successful send and its history row.

    The ``post_log`` row is the evidence that stops a double-post, so it is
    never at risk from the history row: that one is written inside a savepoint,
    and if it fails only it is rolled back. The send already happened, so a
    problem recording it for analysis is logged, not raised.
    """
    session.add(log)
    await session.flush()  # the log id, for the link
    if published is not None:
        published.post_log_id = log.id
        try:
            async with session.begin_nested():
                # Earlier failed attempts for this platform, counted from the
                # log, which is where they are recorded.
                published.prior_failures = (
                    await session.execute(
                        select(func.count())
                        .select_from(PostLog)
                        .where(
                            PostLog.post_id == log.post_id,
                            PostLog.platform == log.platform,
                            PostLog.status != "success",
                        )
                    )
                ).scalar_one()
                session.add(published)
        except Exception:
            logger.exception(
                "Post %s -> %s went out but its history row could not be written",
                log.post_id,
                log.platform,
            )
    await session.commit()


def _safe_published_row(**kwargs: Any) -> PublishedPost | None:
    """Build the history row, or None if that fails.

    The send has already happened when this runs. A bug in describing it for
    analysis must not take down the post loop -- the remaining platforms would
    never be tried and ``post_log`` would miss this success.
    """
    try:
        return _published_row(**kwargs)
    except Exception:
        logger.exception("Could not build the history row for post %s", kwargs["post"].id)
        return None


def _link_count(content: PostContent) -> int:
    """The links a post carries: ``links`` lists them all, ``link`` alone is the first."""
    return len([u for u in content.links if u]) or (1 if content.link else 0)


def _published_row(
    *,
    post: ScheduledPost,
    platform: str,
    result: Any,
    sent: PostContent,
    options: dict | None,
    adapter: Any,
    attempt: int,
    side_effects: dict,
    tags_added: list[str],
    notes: dict,
    links: int = 0,
    link_placement: str | None = None,
) -> PublishedPost:
    """The history row for one successful platform send, as of this attempt."""
    snapshot = side_effects.get("snapshot") or {}
    card = side_effects.get("card") or {}
    topic_option = getattr(adapter, "topic_option", None)

    extra: dict[str, Any] = {k: v for k, v in notes.items() if v}
    # How many links the post carried and where the first went on this platform
    # (post / comment / card / inline / thread_last), for the metrics app to compare.
    # Always written, 0 included: an older row without it is "not recorded", not "none".
    extra["links"] = links
    if links and link_placement:
        extra["link_placement"] = link_placement
    if side_effects.get("news"):
        extra["news"] = side_effects["news"]
    if side_effects.get("card_extra"):
        # The design choices, so results can later be compared across them.
        extra["card"] = side_effects["card_extra"]
    try:
        extra["response"] = json.loads(_as_json(result.response) or "null")
    except (TypeError, ValueError):
        extra["response"] = None

    return PublishedPost(
        post_id=post.id,
        platform=platform,
        external_id=(str(result.external_id)[:500] if result.external_id else None),
        permalink=(str(result.url)[:1000] if result.url else None),
        attempt_number=attempt,
        posted_at=utcnow(),
        scheduled_time=post.scheduled_time,
        content_type=post.content_type,
        quote_id=snapshot.get("quote_id") or post.quote_id,
        quote_text=snapshot.get("quote_text"),
        author_name=(snapshot.get("author_name") or None),
        author_field=snapshot.get("author_field"),
        text_sent=sent.text,
        hashtags_sent=" ".join(tags_added)[:500] or None,
        topic=((options or {}).get(topic_option) if topic_option else None),
        image_count=len(sent.image_paths),
        card_preset=card.get("preset") or None,
        card_theme=card.get("theme") or None,
        author_image_id=side_effects.get("author_image_id"),
        attribution=card.get("attribution"),
        extra=extra or None,
    )


async def _record(session: AsyncSession, log: PostLog) -> None:
    """Persist one platform's outcome immediately.

    Committed per platform rather than once at the end of the run: this row is
    the only evidence that the platform took the post, and ``already_succeeded``
    is what stops the next attempt sending it twice. Held in an uncommitted
    transaction across the remaining platforms' network calls, it would be lost
    by exactly the crash that makes a re-attempt happen.
    """
    session.add(log)
    await session.commit()


async def _next_attempt(session: AsyncSession, post: ScheduledPost) -> int:
    """One more than the highest attempt already logged for this post.

    Not ``retry_count + 1``: the manual Retry button re-runs a post without
    resetting ``retry_count``, so after the automatic retries were used up it
    repeated the last attempt number and two different attempts shared one.
    """
    highest = (
        await session.execute(
            select(func.max(PostLog.attempt_number)).where(PostLog.post_id == post.id)
        )
    ).scalar_one_or_none()
    return max(post.retry_count + 1, (highest or 0) + 1)


async def already_succeeded(session: AsyncSession, post_id: int) -> set[str]:
    """Platforms that have already accepted this post.

    Consulted before every attempt so a retry never double-posts.
    """
    rows = await session.execute(
        select(PostLog.platform).where(
            PostLog.post_id == post_id, PostLog.status == "success"
        )
    )
    return set(rows.scalars().all())


async def execute_post(
    session: AsyncSession,
    post: ScheduledPost,
    *,
    force_dry_run: bool = False,
) -> PostOutcome:
    """Publish one post. Commits its own work.

    Never raises for an ordinary platform failure -- those are recorded and
    reflected in the returned outcome.

    Serialised against every other send; see _send_lock.
    """
    async with _send_lock():
        # Drop whatever this session already read before it got the lock.
        #
        # Under MySQL (InnoDB, REPEATABLE READ) a session's first read fixed a
        # view of the database that the rest of its transaction kept seeing.
        # _fire loads its post -- that read -- and only then waits here, so by
        # the time it ran, the send it was queued behind had committed a
        # last_posted the waiting session's view was too old to contain, and
        # the rotation picked the same quote again. PostgreSQL's default, READ
        # COMMITTED, takes a fresh view per statement, so this is no longer
        # needed there; it stays so the rotation is right under any isolation
        # level the database is set to.
        #
        # commit() rather than rollback(): both end the transaction, but
        # rollback() expires every loaded instance, and the next attribute read
        # on `post` would be a lazy load with no greenlet to run it in.
        await session.commit()
        return await _execute_post(session, post, force_dry_run=force_dry_run)


async def _execute_post(
    session: AsyncSession,
    post: ScheduledPost,
    *,
    force_dry_run: bool = False,
) -> PostOutcome:
    attempt = await _next_attempt(session, post)
    targets = normalise_platforms(post.platforms)

    if not targets:
        return await _finish(
            session, post, "failed", message="No platforms selected for this post."
        )

    # Build content first: if it cannot be built, nothing was sent anywhere and
    # the post is skipped rather than retried.
    try:
        content, side_effects = await build_content(session, post)
    except ContentUnavailable as exc:
        logger.warning("Post %s skipped: %s", post.id, exc)
        return await _finish(session, post, "skipped", message=str(exc))
    except Exception as exc:
        logger.exception("Post %s: content build failed", post.id)
        return await _finish(
            session, post, "failed", message=f"Could not build content: {exc}"
        )

    done = await already_succeeded(session, post.id)
    pending_targets = {p: o for p, o in targets.items() if p not in done}

    if not pending_targets:
        return await _finish(session, post, "posted", message="Already posted.")

    results: list[PlatformOutcome] = []

    # Each adapter keeps what it opened (Bluesky's logged-in session) for its
    # post, thread and link comment, and lets go of it here.
    used: list[Any] = []
    try:
        for platform, options in pending_targets.items():
            try:
                adapter = await registry.get_adapter(
                    session, platform, force_dry_run=force_dry_run
                )
                used.append(adapter)
            except ValueError:
                results.append(
                    PlatformOutcome(
                        platform=platform,
                        ok=False,
                        error=f"Unknown platform {platform!r}.",
                        log_status="failed",
                    )
                )
                continue

            try:
                # Inside the try: shaping refuses a link the platform will not
                # take (Threads' first post), which is that platform's failure.
                shaped = shape_for_platform(content, adapter, options)
                sent, options = shaped.content, shaped.options
                result = await adapter.post(sent, options)
            except PlatformError as exc:
                logger.warning("Post %s -> %s failed: %s", post.id, platform, exc.message)
                await _record(
                    session,
                    PostLog(
                        post_id=post.id,
                        platform=platform,
                        status=exc.log_status,
                        http_status_code=exc.http_status,
                        error_message=exc.message,
                        response_json=_as_json(exc.response),
                        attempt_number=attempt,
                    )
                )
                results.append(
                    PlatformOutcome(
                        platform=platform,
                        ok=False,
                        error=exc.message,
                        retryable=exc.retryable,
                        log_status=exc.log_status,
                    )
                )
                continue
            except Exception as exc:
                # An adapter raising something other than PlatformError is a bug in
                # that adapter; it must not take down the others or the scheduler.
                logger.exception("Post %s -> %s raised", post.id, platform)
                message = f"{type(exc).__name__}: {exc}"
                await _record(
                    session,
                    PostLog(
                        post_id=post.id,
                        platform=platform,
                        status="failed",
                        error_message=message,
                        attempt_number=attempt,
                    )
                )
                results.append(
                    PlatformOutcome(
                        platform=platform,
                        ok=False,
                        error=message,
                        retryable=True,
                        log_status="failed",
                    )
                )
                continue

            logger.info(
                "Post %s -> %s ok (%s)", post.id, platform, result.external_id or "no id"
            )
            response = _with_note(
                _with_note(result.response, shaped.trim_note), shaped.tag_note, key="hashtags"
            )
            thread = (
                _thread_progress(
                    result, shaped.thread, shaped.thread_media, dry_run=isinstance(adapter, DryRunAdapter)
                )
                if len(shaped.thread) > 1
                else None
            )
            if thread is not None:
                # Saved with the first post, so a crash before any reply still
                # leaves enough to finish the thread from where it stopped.
                response = {**(response if isinstance(response, dict) else {"response": response}), "thread": thread}
            success_log = PostLog(
                post_id=post.id,
                platform=platform,
                post_external_id=result.external_id,
                status="success",
                http_status_code=result.http_status,
                response_json=_as_json(response),
                attempt_number=attempt,
            )
            published = _safe_published_row(
                post=post,
                platform=platform,
                result=result,
                sent=sent,
                options=options,
                adapter=adapter,
                attempt=attempt,
                side_effects=side_effects,
                tags_added=shaped.tags_added,
                notes={"images_sent": shaped.trim_note, "hashtags": shaped.tag_note},
                links=_link_count(content),
                link_placement=shaped.link_placement,
            )
            await _record_success(session, success_log, published)

            # Only after the success is committed: the post is live, and the log
            # row is what stops a re-attempt posting it twice. A crash or failure
            # from here on can cost the comment, never duplicate the post.
            if shaped.comment_link:
                note = await _post_link_comment(adapter, result, shaped.comment_link)
                await _annotate_success(session, success_log, published, note)
            if thread is not None:
                await _post_thread(session, adapter, options, success_log, published, thread)
            results.append(
                PlatformOutcome(
                    platform=platform,
                    ok=True,
                    external_id=result.external_id,
                    url=result.url,
                )
            )
    finally:
        for adapter in used:
            await _close_quietly(adapter)

    any_success = any(r.ok for r in results) or bool(done)
    failures = [r for r in results if not r.ok]

    # Only record content side effects once something actually went out --
    # otherwise a total failure would still burn the quote's cooldown -- and
    # only on the attempt where the first platform took it. A retry after a
    # partial failure is the same post going to the platforms that missed it:
    # counting it again made the quote and its photo look used twice.
    if any(r.ok for r in results) and not done:
        await _apply_side_effects(session, post, side_effects)

    if not failures:
        return await _finish(session, post, "posted", results=results)

    retryable = [r for r in failures if r.retryable]
    if retryable and post.retry_count < post.max_retries:
        return await _schedule_retry(session, post, results)

    status = "partial" if any_success else "failed"
    message = "; ".join(f"{r.platform}: {r.error}" for r in failures)
    return await _finish(session, post, status, results=results, message=message)


async def _apply_side_effects(
    session: AsyncSession, post: ScheduledPost, side_effects: dict
) -> None:
    """Persist what the content build consumed: quote usage, the rendered card."""
    if "quote_id" in side_effects:
        post.quote_id = side_effects["quote_id"]

    if "generated_image_path" in side_effects:
        post.generated_image_path = side_effects["generated_image_path"]

    # Counted in SQL, not read-modify-write in Python: two sessions touching
    # one row would each read the old value and write the same new one, losing
    # an increment. times_posted is part of the rotation's ORDER BY, so a lost
    # increment makes an over-used quote look under-used and get picked again.
    quote_id = side_effects.get("quote_id") or post.quote_id
    if quote_id and post.content_type in ("quote", "quote_image"):
        await session.execute(
            update(Quote)
            .where(Quote.id == quote_id)
            .values(last_posted=utcnow(), times_posted=Quote.times_posted + 1)
        )

    if "author_image_id" in side_effects:
        await session.execute(
            update(AuthorImage)
            .where(AuthorImage.id == side_effects["author_image_id"])
            .values(last_used=utcnow(), times_used=AuthorImage.times_used + 1)
        )


async def _schedule_retry(
    session: AsyncSession, post: ScheduledPost, results: list[PlatformOutcome]
) -> PostOutcome:
    """Push the post back to pending at a later time.

    Reusing 'pending' rather than inventing a retry state means a retry is
    rehydrated after a restart by exactly the same path as any other post.
    """
    index = min(post.retry_count, len(RETRY_BACKOFF_MINUTES) - 1)
    delay = timedelta(minutes=RETRY_BACKOFF_MINUTES[index])
    next_time = utcnow() + delay

    post.retry_count += 1
    post.status = "pending"
    post.scheduled_time = next_time
    failures = [r for r in results if not r.ok]
    post.error_message = (
        f"Attempt {post.retry_count} of {post.max_retries}: "
        + "; ".join(f"{r.platform}: {r.error}" for r in failures)
    )

    await session.commit()

    logger.info(
        "Post %s retrying %d platform(s) at %s (attempt %d/%d)",
        post.id,
        len(failures),
        next_time,
        post.retry_count,
        post.max_retries,
    )

    return PostOutcome(
        status="pending",
        results=results,
        message=post.error_message,
        retry_scheduled_for=next_time,
    )


async def _finish(
    session: AsyncSession,
    post: ScheduledPost,
    status: str,
    *,
    results: list[PlatformOutcome] | None = None,
    message: str | None = None,
) -> PostOutcome:
    post.status = status
    post.error_message = message
    if status in ("posted", "partial"):
        post.posted_at = utcnow()

    # Captured before the commit expires the instance -- reading them
    # afterwards would be a lazy load with no greenlet.
    post_id = post.id
    has_media = status == "posted" and any(p.is_file() for p in image_post_files(post))

    await session.commit()

    # Only once it has fully posted: a partial or failed post is retried, and a
    # retry needs the photo. Not deleted here but a minute from now, by a job
    # of its own (clear_post_media); a restart that loses the job is caught by
    # sweep_posted_media at the next startup.
    if has_media:
        from hub.posting.services.scheduler_service import scheduler_service

        scheduler_service.schedule_media_cleanup(post_id)

    logger.info("Post %s finished: %s", post_id, status)
    return PostOutcome(status=status, results=results or [], message=message)


def _check_gifs(paths: list[Path], adapter: Any) -> None:
    """Refuse an animated GIF where it cannot go, or cannot go with company.

    That platform fails with a message that says why; the others, which take
    it, still send. A GIF is always alone in its post: Mastodon and Facebook
    take one GIF or some photos, never both.
    """
    gifs = [p for p in paths if Path(p).suffix.lower() == ".gif"]
    if not gifs:
        return
    name = _platform_name(adapter)
    if not getattr(adapter, "supports_gif", False):
        raise PlatformError(
            f"{name} does not take an animated GIF here. Leave {name} unticked, "
            "or use a photo instead.",
            invalid_content=True,
        )
    if len(paths) > 1:
        raise PlatformError(
            f"{name} sends a GIF on its own: it cannot go in the same post as "
            "another photo. Put the GIF in a post of its own.",
            invalid_content=True,
        )


def _fit_images(
    content: PostContent, adapter: Any, images: list[Path] | None = None
) -> tuple[PostContent, str | None]:
    """The content as one platform can take it, plus a note if it was trimmed.

    A post with more photos than a platform allows still goes out: that
    platform gets the first few and the log says so, rather than the whole
    platform failing over a count. A copy, so the others see the full list.
    ``images`` stands in for ``content.image_paths`` -- one post of a thread.
    """
    paths = list(content.image_paths if images is None else images)
    _check_gifs(paths, adapter)
    cap = getattr(adapter, "max_images", None)
    total = len(paths)
    if cap is None or total <= cap:
        return (content if images is None else replace(content, image_paths=paths)), None

    note = f"{cap} of {total} images"
    logger.info("%s takes at most %d images; sending the first %d of %d", adapter.name, cap, cap, total)
    return replace(content, image_paths=paths[:cap]), note


def _with_note(response: Any, note: str | None, *, key: str = "images_sent") -> Any:
    """Add a note (images trimmed, hashtags added) to whatever the adapter
    returned, for the log row."""
    if not note:
        return response
    if isinstance(response, dict):
        return {**response, key: note}
    return {"response": response, key: note}


@dataclass
class Shaped:
    """One platform's version of a post, ready to send."""

    content: PostContent
    options: dict | None
    trim_note: str | None = None
    tag_note: str | None = None
    tags_added: list[str] = field(default_factory=list)
    #: "post", "comment", or None when the post has no link.
    link_placement: str | None = None
    #: The posts of a thread on this platform, the first being ``content``'s
    #: text; empty when this is a single post.
    thread: list[str] = field(default_factory=list)
    #: What each post of ``thread`` carries beyond its text, aligned with it:
    #: ``{"images": [path, ...], "topic": str | None}``. Empty for a single post.
    thread_media: list[dict] = field(default_factory=list)
    #: What goes in the first comment, when anything does.
    comment_link: str | None = None
    #: Things the operator should know before sending: hashtags left off.
    warnings: list[str] = field(default_factory=list)


#: Where a link goes in the text: ``[link 1]``, ``[link 2]``... ``[link]`` is the first.
LINK_MARKER = re.compile(r"\[\s*link(?:\s*(\d{1,2}))?\s*\]", re.IGNORECASE)


def post_links(content: PostContent) -> list[str]:
    """Every link on the post, the first being ``content.link``."""
    links = [str(link).strip() for link in content.links or [] if str(link).strip()]
    if content.link and content.link not in links:
        links.insert(0, content.link)
    return links


def _fill_markers(text: str, links: list[str], used: set[int], *, blank: bool = False) -> str:
    """The text with each marker replaced by its address (or by nothing)."""

    def put(match: re.Match) -> str:
        number = int(match.group(1) or 1)
        if not 1 <= number <= len(links):
            have = f"{len(links)} link{'' if len(links) == 1 else 's'}"
            raise PlatformError(
                f"The text has [link {number}], but the post has {have}.", invalid_content=True
            )
        used.add(number - 1)
        return "" if blank else links[number - 1]

    filled = LINK_MARKER.sub(put, text or "")
    if blank:
        filled = re.sub(r"[ \t]{2,}", " ", filled)
        filled = re.sub(r" +([.,;:!?])", r"\1", filled).strip()
    return filled


def _dropped_warning(adapter: Any, dropped: list[str]) -> list[str]:
    if not dropped:
        return []
    tags = " ".join(f"#{t.lstrip('#')}" for t in dropped)
    return [f"{_platform_name(adapter)}: {tags} won't fit and will be left off."]


def _platform_name(adapter: Any) -> str:
    # The platform's own name, not "Bluesky (dry run)".
    return (getattr(adapter, "wrapped", None) or adapter).display_name


def shape_for_platform(content: PostContent, adapter: Any, options: dict | None) -> Shaped:
    """Everything that turns the shared content into what one platform gets.

    The order matters: links are placed *before* hashtags are fitted, so the
    tag fitting measures the text as it will really be sent. The curator's
    validation endpoint calls this too, so "would this fit?" and "what was
    sent" can never disagree.

    Links: a ``[link N]`` marker puts that address where it was typed. Link 1
    without a marker goes where the platform puts a link (a card, the first
    comment, the text); further unmarked links close the post. In a thread the
    first comment is never used -- it would land between the thread's posts --
    so an unmarked link 1 that would go there closes the thread instead, and a
    platform with ``no_link_in_first_post`` (Threads) refuses a marker that
    lands in the first post. Raises PlatformError (invalid content) for a
    marker the post has no link for, or one Threads will not take.
    """
    links = post_links(content)
    first = links[0] if links else None
    keep_off_first = getattr(adapter, "no_link_in_first_post", False)
    threading = bool(content.thread) and getattr(adapter, "supports_threads", False)
    # Photos placed on particular posts are checked post by post below; with
    # none placed they are all the first post's, as they always were.
    placed = threading and any(content.thread_images)
    if placed:
        sent, trim_note = content, None
    else:
        sent, trim_note = _fit_images(content, adapter)
    used: set[int] = set()
    parts = [_fill_markers(part, links, used) for part in content.thread] if threading else []
    text = _fill_markers(sent.text, links, used)
    first_marked = 0 in used
    extras = [link for i, link in enumerate(links) if i > 0 and i not in used]
    limited = getattr(adapter, "uses_hashtags", True) and getattr(adapter, "max_text_length", None) is not None

    if threading:
        candidates: list[str] = []
        if content.hashtags and adapter.uses_hashtags:
            candidates = hashtags.tags_to_add("\n".join(parts), content.hashtags)
        tagline = " ".join(f"#{t}" for t in candidates) or None
        part_lines: list[str | None] = []
        if adapter.uses_hashtags and any(content.thread_hashtags):
            for i, part in enumerate(parts):
                own = content.thread_hashtags[i] if i < len(content.thread_hashtags) else []
                found = hashtags.tags_to_add(part, own) if own else []
                part_lines.append(" ".join(f"#{t}" for t in found) or None)
            if candidates:
                # A tag a part already carries is not repeated on the last post.
                taken = {t.lower().lstrip("#") for line in part_lines if line for t in line.split()}
                candidates = [t for t in candidates if t.lower() not in taken]
                tagline = " ".join(f"#{t}" for t in candidates) or None
        probe = replace(sent, text=text, link=first)
        placement = _link_placement(probe, adapter, options) if first else None
        unmarked = bool(first) and not first_marked
        first_at_end = unmarked and (
            content.thread_link_last or keep_off_first or placement == "comment"
        )
        end_links = ([first] if first_at_end else []) + extras
        lead_cost = 0
        if unmarked and not first_at_end and placement == "post":
            lead_cost = adapter.text_length(f"x\n\n{first}") - adapter.text_length("x")
        split = thread_split.split_thread(
            parts,
            adapter.max_text_length,
            adapter.text_length,
            numbered=content.thread_numbered,
            tail=tagline,
            lead_cost=lead_cost,
            end="\n".join(end_links) or None,
            part_tags=part_lines or None,
        )
        if len(split.posts) > 1:
            posts = split.posts
            media, media_notes = _thread_media(content, adapter, split.origins, placed)
            if placed:
                trim_note = media_notes[0] if media_notes else None
            if keep_off_first and any(links[i] in posts[0] for i in used):
                markers = ", ".join(f"[link {i + 1}]" for i in sorted(used) if links[i] in posts[0])
                raise PlatformError(
                    f"{_platform_name(adapter)} can't take a link in the first post of a thread: "
                    f"move {markers} to a later post.",
                    invalid_content=True,
                )
            head = replace(
                sent, text=posts[0], hashtags=[],
                link=None if (first_at_end or first_marked) else first,
            )
            if placed:
                head = replace(head, image_paths=media[0]["fitted"])
            head, placement = _place_link(head, adapter, options)
            if first_at_end:
                placement = "thread_last"
            elif first_marked and placement is None:
                placement = "inline"
            return Shaped(
                content=head,
                options=_with_topic(options, content, adapter),
                trim_note=trim_note,
                tags_added=[f"#{t.lstrip('#')}" for t in split.tags_added],
                link_placement=placement,
                thread=[head.text, *posts[1:]],
                thread_media=[
                    {"images": [str(p) for p in m["fitted"]], "topic": m["topic"]} for m in media
                ],
                comment_link=head.link if placement == "comment" else None,
                warnings=_dropped_warning(adapter, split.tags_dropped + split.part_tags_dropped)
                if limited else [],
            )
        # It fits in one post here: shaped as a single post below.
        if placed:
            sent, trim_note = _fit_images(content, adapter)

    comment_extra: list[str] = []
    if keep_off_first and used:
        # One post on Threads: a link typed into it goes to the first comment
        # instead, as an unmarked one does, and its marker leaves the text.
        text = _fill_markers(sent.text, links, set(), blank=True)
        comment_extra = [links[i] for i in sorted(used) if i > 0]
        first_marked = False
    if extras and keep_off_first:
        comment_extra += extras
    elif extras:
        text = f"{text}\n\n" + "\n".join(extras)
    sent = replace(sent, text=text, link=first)
    if first_marked:
        # Already in the text: keep only a card for it, where cards are made.
        placement = _link_placement(sent, adapter, options)
        if placement == "card":
            sent, placement = replace(sent, link=None, card_link=first), "card"
        else:
            sent, placement = replace(sent, link=None), "inline"
    else:
        sent, placement = _place_link(sent, adapter, options)
    comment = None
    if placement == "comment":
        comment = "\n".join([first, *comment_extra]) if first else None
    elif comment_extra:
        sent = replace(sent, text=f"{sent.text}\n\n" + "\n".join(comment_extra))
    candidates = (
        hashtags.tags_to_add(sent.text, content.hashtags)
        if content.hashtags and getattr(adapter, "uses_hashtags", True) else []
    )
    sent, tag_note, tags_added = _fit_tags(sent, adapter)
    dropped = candidates[len(tags_added):] if limited else []
    return Shaped(
        content=sent,
        options=_with_topic(options, content, adapter),
        trim_note=trim_note,
        tag_note=tag_note,
        tags_added=tags_added,
        link_placement=placement,
        thread=[],
        comment_link=comment,
        warnings=_dropped_warning(adapter, dropped) + _text_left_off(sent, adapter),
    )


def _text_left_off(sent: PostContent, adapter: Any) -> list[str]:
    """Say so where a photo post goes out without its words (Reddit)."""
    if getattr(adapter, "text_with_images", True) or not sent.image_paths:
        return []
    if not (sent.text or "").strip():
        return []
    return [
        f"{_platform_name(adapter)}: a post with a photo goes out as the photo and "
        "its title only -- the text and any link are not sent there."
    ]


def _thread_media(
    content: PostContent, adapter: Any, origins: list[int], placed: bool
) -> tuple[list[dict], list[str]]:
    """What each post of a thread carries besides its text.

    A part's photos go on the first post cut from it, its topic on every post
    cut from it (only where the platform has a topic field at all). With no
    photos placed, the first post keeps all of them, as before. Raises
    PlatformError for a post whose photos this platform cannot take -- a GIF
    beside another photo, or any GIF where GIFs are not supported.
    """
    has_topic = bool(getattr(adapter, "topic_option", None))
    media: list[dict] = []
    notes: list[str] = []
    seen: set[int] = set()
    for at, part in enumerate(origins):
        first_of_part = part not in seen
        seen.add(part)
        if placed:
            mine = content.thread_images[part] if first_of_part and part < len(content.thread_images) else []
            fitted_content, note = _fit_images(content, adapter, list(mine))
            fitted = list(fitted_content.image_paths)
            if note:
                notes.append(f"post {at + 1}: {note}")
        else:
            fitted = []
        topic = content.thread_topics[part] if has_topic and part < len(content.thread_topics) else ""
        media.append({"fitted": fitted, "topic": topic or None})
    return media, notes


def link_placement_for(adapter: Any, options: dict | None) -> str:
    """"post", "comment" or "card" for this platform: the post's option, else
    its default.

    Each falls back to one the platform can do -- a card to a comment, either
    to the text -- so a link is never silently dropped.
    """
    wanted = str((options or {}).get("link_placement") or "").strip().lower()
    can_comment = getattr(adapter, "supports_link_comment", False)
    can_card = getattr(adapter, "supports_link_card", False)
    if wanted not in ("post", "comment", "card"):
        if getattr(adapter, "link_in_comment_default", False):
            wanted = "comment"
        else:
            wanted = "card" if can_card else "post"
    if wanted == "card" and not can_card:
        wanted = "comment"
    if wanted == "comment" and not can_comment:
        return "post"
    return wanted


def _link_placement(content: PostContent, adapter: Any, options: dict | None) -> str:
    placement = link_placement_for(adapter, options)
    if placement == "card" and content.has_images():
        # A Bluesky post carries photos or a link card, not both: the photos
        # stay, and the link goes in the first reply instead.
        placement = "comment" if getattr(adapter, "supports_link_comment", False) else "post"
    return placement


def _place_link(
    content: PostContent, adapter: Any, options: dict | None
) -> tuple[PostContent, str | None]:
    """Put the link in the text, take it out for a first comment, or move it
    to ``card_link`` for a preview card that costs no characters.

    In the text, it is appended here rather than left to the adapter, because
    the adapter appends *after* hashtags were fitted -- a Bluesky post with
    its tags could then overflow 300 by the length of the link. For a comment,
    ``link`` is cleared on this platform's copy so the adapter neither appends
    it nor (Facebook) attaches it as the post's link card.
    """
    if not content.link:
        return content, None
    placement = _link_placement(content, adapter, options)
    if placement == "card":
        return replace(content, link=None, card_link=content.link), "card"
    if placement == "comment":
        return replace(content, link=None), "comment"
    text = content.text or ""
    if content.link not in text:
        text = f"{text}\n\n{content.link}".strip()
    return replace(content, text=text), "post"


def _thread_progress(
    result: PostResult, posts: list[str], media: list[dict] | None = None, *, dry_run: bool
) -> dict[str, Any]:
    """What a thread needs to carry on: its posts, how many went, the first and
    the latest post's ids. Stored on the success log row. ``media`` is each
    post's photos and topic, so a thread finished later sends the same."""
    head = {"external_id": result.external_id, "response": result.response}
    return {
        "posts": list(posts),
        "media": list(media or []),
        "sent": 1,
        "ids": [result.external_id],
        "root": head,
        "last": head,
        "error": None,
        "dry_run": dry_run,
    }


def thread_note(progress: dict[str, Any] | None) -> str | None:
    if not progress:
        return None
    total, sent = len(progress.get("posts") or []), int(progress.get("sent") or 0)
    if sent >= total:
        return f"thread: all {total} posts sent"
    note = f"thread: {sent} of {total} posts sent"
    if progress.get("error"):
        note += f"; stopped: {progress['error']}"
    return note


def thread_incomplete(progress: dict[str, Any] | None) -> bool:
    return bool(progress) and int(progress.get("sent") or 0) < len(progress.get("posts") or [])


async def _reply(
    adapter: Any,
    root: PostResult,
    parent: PostResult,
    text: str,
    options: dict | None,
    *,
    images: list[Path] | None = None,
    topic: str | None = None,
) -> PostResult:
    """One reply, re-tried briefly on a retryable error.

    ``images`` and ``topic`` are this post's own; the topic fills the
    platform's topic option for this reply alone.
    """
    topic_option = getattr(getattr(adapter, "wrapped", None) or adapter, "topic_option", None)
    if topic and topic_option:
        options = {**(options or {}), topic_option: topic}
    extra = {"images": images} if images else {}
    delays = (0.0, *THREAD_REPLY_DELAYS)
    for attempt, delay in enumerate(delays):
        if delay:
            await asyncio.sleep(delay)
        try:
            return await adapter.post_reply(root, parent, text, options, **extra)
        except PlatformError as exc:
            if not exc.retryable or attempt == len(delays) - 1:
                raise
            logger.info("Thread reply on %s failed (%s); trying again", adapter.name, exc.message)
    raise AssertionError("unreachable")


async def _post_thread(
    session: AsyncSession,
    adapter: Any,
    options: dict | None,
    log: PostLog,
    published: PublishedPost | None,
    progress: dict[str, Any],
) -> dict[str, Any]:
    """Post a thread's remaining replies, one after another. Never raises.

    The first post is live and recorded before this runs, so -- as with the
    link comment -- a failure stops the thread rather than failing the post,
    which a retry would then send a second time. Progress is committed after
    every reply, so finishing the thread later (``finish_thread``) starts at
    the first reply that did not go out and never repeats one that did.
    """
    root = PostResult(**progress["root"])
    parent = PostResult(**progress["last"])
    posts = progress["posts"]
    media = progress.get("media") or []
    while progress["sent"] < len(posts):
        text = posts[progress["sent"]]
        mine = media[progress["sent"]] if progress["sent"] < len(media) else {}
        # A photo that is no longer on disk is left off rather than stopping the
        # thread for good: a finished post's copies are cleared a minute after.
        images = [Path(p) for p in mine.get("images") or [] if Path(p).is_file()]
        if len(images) < len(mine.get("images") or []):
            progress["skipped_images"] = progress.get("skipped_images", 0) + len(mine["images"]) - len(images)
        try:
            reply = await _reply(
                adapter, root, parent, text, options, images=images, topic=mine.get("topic")
            )
        except PlatformError as exc:
            progress["error"] = exc.message
            logger.warning("Thread on %s stopped at %s of %s: %s", adapter.name, progress["sent"], len(posts), exc.message)
            await _save_thread(session, log, published, progress)
            break
        except Exception as exc:
            logger.exception("Thread reply on %s raised", adapter.name)
            progress["error"] = f"{type(exc).__name__}: {exc}"
            await _save_thread(session, log, published, progress)
            break
        progress["sent"] += 1
        progress["ids"].append(reply.external_id)
        progress["last"] = {"external_id": reply.external_id, "response": reply.response}
        progress["error"] = None
        await _save_thread(session, log, published, progress)
        parent = reply
    return progress


async def _save_thread(
    session: AsyncSession, log: PostLog, published: PublishedPost | None, progress: dict[str, Any]
) -> None:
    post_id = log.post_id
    try:
        try:
            response = json.loads(log.response_json) if log.response_json else {}
        except (TypeError, ValueError):
            response = {"response": log.response_json}
        if not isinstance(response, dict):
            response = {"response": response}
        log.response_json = _as_json({**response, "thread": progress})
        if published is not None and sa_inspect(published).persistent:
            published.extra = {
                **(published.extra or {}),
                "thread": {
                    "sent": progress["sent"],
                    "total": len(progress["posts"]),
                    "ids": progress["ids"],
                    "error": progress.get("error"),
                },
            }
        await session.commit()
    except Exception:
        logger.exception("Could not record thread progress for post %s", post_id)
        await _rollback_and_reload(session)


def log_thread(log: PostLog) -> dict[str, Any] | None:
    """The thread progress stored on a success log row, if any."""
    try:
        response = json.loads(log.response_json) if log.response_json else None
    except (TypeError, ValueError):
        return None
    thread = response.get("thread") if isinstance(response, dict) else None
    return thread if isinstance(thread, dict) and thread.get("posts") else None


async def finish_thread(session: AsyncSession, post_id: int, platform: str) -> dict[str, Any] | None:
    """Carry on a thread that stopped part-way on one platform.

    Under the send lock and re-read inside it, so two clicks cannot both post
    the same reply. Returns the progress, or None when there is nothing to do.
    """
    async with _send_lock():
        await session.commit()
        log = await session.scalar(
            select(PostLog)
            .where(PostLog.post_id == post_id, PostLog.platform == platform, PostLog.status == "success")
            .order_by(PostLog.id.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        progress = log_thread(log) if log is not None else None
        if not thread_incomplete(progress):
            return None
        post = await session.get(ScheduledPost, post_id)
        options = normalise_platforms(post.platforms).get(platform) if post is not None else None
        adapter = await registry.get_adapter(session, platform, force_dry_run=bool(progress.get("dry_run")))
        published = await session.scalar(select(PublishedPost).where(PublishedPost.post_log_id == log.id))
        try:
            return await _post_thread(session, adapter, options, log, published, progress)
        finally:
            await _close_quietly(adapter)


async def _close_quietly(adapter: Any) -> None:
    try:
        await adapter.close()
    except Exception:  # letting go must never fail a post that went out
        logger.warning("Could not close the %s adapter", getattr(adapter, "name", "?"), exc_info=True)


async def _post_link_comment(adapter: Any, result: Any, link: str) -> str:
    """Post the link as a first comment. Returns a note; never raises.

    The post is already live. Raising here would mark it failed and a retry
    would post it a second time, which is worse than a missing comment.
    """
    try:
        comment_id = await adapter.add_link_comment(result, link)
    except PlatformError as exc:
        logger.warning("Link comment on %s failed: %s", adapter.name, exc.message)
        return f"failed: {exc.message}"
    except Exception as exc:
        logger.exception("Link comment on %s raised", adapter.name)
        return f"failed: {type(exc).__name__}: {exc}"
    return f"ok: {comment_id}" if comment_id else "ok"


async def _annotate_success(
    session: AsyncSession, log: PostLog, published: PublishedPost | None, note: str
) -> None:
    """Add the link-comment outcome to the rows already committed. Best effort."""
    post_id = log.post_id
    try:
        try:
            response = json.loads(log.response_json) if log.response_json else None
        except (TypeError, ValueError):
            response = log.response_json
        log.response_json = _as_json(_with_note(response, note, key="link_comment"))
        if published is not None and sa_inspect(published).persistent:
            published.extra = {**(published.extra or {}), "link_comment": note}
        await session.commit()
    except Exception:
        logger.exception("Could not record the link-comment outcome for post %s", post_id)
        await _rollback_and_reload(session)


async def _rollback_and_reload(session: AsyncSession) -> None:
    """Roll back a failed note, then reload what the send still holds.

    A rollback expires every loaded row -- the post, its log row, its history
    row -- and the send carries on reading them (the next platform, the next
    reply, the final status). Read expired, each is a lazy load with no
    greenlet to run it in, so one failed note used to fail the whole send.
    Best effort: if the database is gone, the next read raises anyway and the
    scheduler's own handler marks the post.
    """
    rows = [obj for obj in session.identity_map.values() if sa_inspect(obj).persistent]
    await session.rollback()
    for obj in rows:
        try:
            await session.refresh(obj)
        except Exception:
            logger.warning("Could not reload %r after a rollback", obj)
            return


def _fit_tags(
    content: PostContent, adapter: Any
) -> tuple[PostContent, str | None, list[str]]:
    """The content with as many hashtags as this platform has room for.

    The limit and the count are the platform's own, so a 280-character quote
    gets few or no tags on Bluesky (300) and all of them on Instagram (2200).
    A copy, so the other platforms build from the untouched text.
    """
    if not content.hashtags or not getattr(adapter, "uses_hashtags", True):
        return content, None, []

    text = fit_hashtags(
        content.text,
        content.hashtags,
        length=adapter.text_length,
        limit=adapter.max_text_length,
    )
    if text == content.text:
        return content, f"0 of {len(content.hashtags)}", []

    added = [word for word in text[len(content.text) :].split() if word.startswith("#")]
    return replace(content, text=text), f"{len(added)} of {len(content.hashtags)}", added


def _with_topic(options: dict | None, content: PostContent, adapter: Any) -> dict | None:
    """Fill a platform's topic option from the content, unless one was typed."""
    option = getattr(adapter, "topic_option", None)
    if not option or not content.topic:
        return options
    options = dict(options or {})
    if not str(options.get(option) or "").strip():
        options[option] = content.topic
    return options


def image_post_files(post: ScheduledPost) -> list[Path]:
    """Every file a post's photos put on disk: the uploads, the sendable copies
    and Instagram's cropped variants.

    A recurring post keeps its uploads -- the next occurrence is sent from the
    same ones -- and gives up only the copies, which are named after this row.
    """
    uploads = [Path(raw) for raw in (post.options or {}).get("image_paths", []) or []]
    if post.content_type not in ("image", "custom_card") and not uploads:
        return []

    files = [] if post.recurrence else list(uploads)
    # One copy per photo, and Instagram's cropped variant of each. Named by
    # position rather than globbed, so post-1 can never pick up post-12.
    for index in range(max(1, len(uploads))):
        files += copy_variants(post.id, index)
    return files


async def clear_post_media(session: AsyncSession, post_id: int) -> int:
    """Delete a posted post's photos from disk, and their paths from the row.

    Only for a post that is ``posted``: a retry of anything else still needs
    them. The row keeps no path to a file that is gone, so nothing later tries
    to send or show one. Returns how many files were removed.
    """
    post = await session.get(ScheduledPost, post_id)
    if post is None or post.status != "posted":
        return 0

    files = image_post_files(post)
    present = [path for path in files if path.is_file()]
    discard([str(path) for path in present])
    # Their R2 copies too, if Threads or Instagram had them: R2 holds only sendable copies,
    # and only of files that were made. Never fails the cleanup; the bucket's one-day rule
    # catches anything left.
    generated = settings.generated_dir.resolve()
    await r2.delete([path for path in present if path.resolve().parent == generated])

    deleted = {str(path) for path in files}
    options = dict(post.options or {})
    if not post.recurrence and options.pop("image_paths", None) is not None:
        post.options = options or None
    if post.generated_image_path in deleted:
        post.generated_image_path = None
    await session.commit()

    if present:
        logger.info("Post %s: removed %d posted image file(s)", post_id, len(present))
    return len(present)


async def sweep_posted_media(session: AsyncSession, *, older_than_seconds: int) -> int:
    """Clear the photos of posted posts whose delete job never ran.

    That job lives in memory, so a restart inside its minute loses it. Only
    rows posted more than ``older_than_seconds`` ago, so a post another process
    sent a moment ago still gets its full delay.
    """
    cutoff = utcnow() - timedelta(seconds=older_than_seconds)
    rows = (
        await session.execute(
            select(ScheduledPost).where(
                ScheduledPost.status == "posted",
                ScheduledPost.posted_at <= cutoff,
                ScheduledPost.posted_at >= cutoff - timedelta(days=30),
            )
        )
    ).scalars().all()
    candidates = [
        post.id for post in rows if any(path.is_file() for path in image_post_files(post))
    ]
    removed = 0
    for post_id in candidates:
        removed += await clear_post_media(session, post_id)
    return removed


def _as_json(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(value, default=str)[:60_000]
    except (TypeError, ValueError):
        return str(value)[:60_000]
