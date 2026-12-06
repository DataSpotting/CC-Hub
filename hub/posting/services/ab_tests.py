"""A/B tests: grouping posts that are the same idea done differently, and comparing them.

A test changes one thing (``CHANGE_KINDS``) and has two or more versions ("A",
"B"...), each holding posts: live platform posts, or posts still to go out, which
count with every platform post they become. The comparison is fair by
construction, the operator's rules:

* **Same age only.** Versions are compared at one checkpoint (day 7 by
  preference), the smallest one at which *every* post on that platform has a
  reading -- never a 30-day reading against a 1-day one.
* **Platform by platform.** Only posts on the same platform are compared; a
  total across platforms is given only when every version went to the same ones.
* **Per 1,000 followers** on the day each post went out (``AccountSnapshot``), as
  followers change between posts. Without a follower count for that platform the
  raw interactions are compared instead, and the comparison says so.

"Interactions" is the app's one definition (``EngagementSnapshot.interactions``:
likes, reposts, replies and quotes, with the author's own replies already taken
out of replies), so a test agrees with the Results page and the export.

A test closes itself (``close_due``, in the daily engagement pass) once every
version has a comparable reading, and keeps that verdict; the 30-day comparison
stays available on its page.
"""

from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from hub.posting.models import (
    AccountSnapshot,
    EngagementSnapshot,
    PostComment,
    PostTest,
    PostTestMember,
    PostTestVariant,
    PublishedPost,
    ScheduledPost,
)
from hub.posting.services.platforms import registry

#: What a test changes. One thing per test, or the result cannot be put down to it.
CHANGE_KINDS: dict[str, str] = {
    "wording": "Wording",
    "photo": "Photo or no photo",
    "meme": "Meme or no meme",
    "link": "Link or no link",
    "link_placement": "Where the link goes",
    "hashtags": "Hashtags or none",
    "thread": "Thread or single post",
    "card_layout": "Card layout",
    "time": "Time of day",
    "other": "Something else",
}
LABELS = ("A", "B", "C", "D")
PREFERRED_CHECKPOINT = 7
#: A test with no comparable reading this long after its newest post is closed
#: without a verdict: no reading is coming.
GIVE_UP_AFTER = timedelta(days=45)
#: Tests still gathering readings on one platform at once, at most: more would
#: reach the same few hundred followers and muddy each other.
MAX_RUNNING_PER_PLATFORM = 2
RUNNING_WINDOW = timedelta(days=7)
#: Closed tests shown on the dashboard for this long.
RECENT_RESULT_DAYS = 7


class TestError(ValueError):
    """Something the operator asked for that cannot be done, said plainly."""


# --- Reading a test's posts ----------------------------------------------------------


@dataclass
class VariantPosts:
    variant: PostTestVariant
    posts: list[PublishedPost] = field(default_factory=list)
    #: Posts still to go out (or that failed): no platform post to read yet.
    waiting: list[ScheduledPost] = field(default_factory=list)


async def load_test(session: AsyncSession, test_id: int) -> PostTest | None:
    # populate_existing: a test made or changed in this session is in the identity
    # map with its members unloaded or stale, and reading them there would be a
    # lazy load, which async cannot do.
    return await session.scalar(
        select(PostTest)
        .where(PostTest.id == test_id)
        .options(selectinload(PostTest.variants).selectinload(PostTestVariant.members))
        .execution_options(populate_existing=True)
    )


async def variant_posts(session: AsyncSession, test: PostTest) -> list[VariantPosts]:
    """Each version with its live platform posts and the posts still to go out."""
    out = []
    for variant in test.variants:
        entry = VariantPosts(variant)
        published_ids = [m.published_post_id for m in variant.members if m.published_post_id]
        scheduled_ids = [m.scheduled_post_id for m in variant.members if m.scheduled_post_id]
        seen: set[int] = set()
        if published_ids:
            for row in (
                await session.execute(select(PublishedPost).where(PublishedPost.id.in_(published_ids)))
            ).scalars():
                seen.add(row.id)
                entry.posts.append(row)
        if scheduled_ids:
            sent = list(
                (
                    await session.execute(
                        select(PublishedPost).where(PublishedPost.post_id.in_(scheduled_ids))
                    )
                ).scalars()
            )
            for row in sent:
                if row.id not in seen:
                    seen.add(row.id)
                    entry.posts.append(row)
            sent_from = {row.post_id for row in sent}
            for post in (
                await session.execute(select(ScheduledPost).where(ScheduledPost.id.in_(scheduled_ids)))
            ).scalars():
                if post.id not in sent_from:
                    entry.waiting.append(post)
        entry.posts.sort(key=lambda r: (r.platform, r.posted_at))
        out.append(entry)
    return out


# --- Comparing ------------------------------------------------------------------------


@dataclass
class VariantResult:
    label: str
    description: str | None
    posts: list[PublishedPost]
    interactions: int | None = None
    views: int | None = None
    followers: int | None = None
    comments: int = 0

    @property
    def per_1k(self) -> float | None:
        if self.interactions is None or not self.followers:
            return None
        return self.interactions * 1000 / self.followers


@dataclass
class PlatformResult:
    platform: str
    checkpoint: int | None
    variants: list[VariantResult]
    #: True when every version had a follower count, so per-1k is compared.
    per_follower: bool = False
    winner: str | None = None
    #: How far ahead the winner is of the next version, as a percentage; None
    #: when the next had nothing to compare against.
    margin: float | None = None

    @property
    def ready(self) -> bool:
        return self.checkpoint is not None


@dataclass
class Comparison:
    preferred: int
    platforms: list[PlatformResult]
    #: Versions on only one platform each, or with nothing sent: not compared.
    unmatched: list[str] = field(default_factory=list)
    waiting: int = 0
    #: Across every platform, only when all versions went to the same ones.
    total: PlatformResult | None = None

    @property
    def ready(self) -> bool:
        return bool(self.platforms) and all(p.ready for p in self.platforms) and not self.waiting


def _score(result: VariantResult, per_follower: bool) -> float | None:
    return result.per_1k if per_follower else (
        float(result.interactions) if result.interactions is not None else None
    )


def _decide(platform: PlatformResult) -> None:
    platform.per_follower = all(v.followers for v in platform.variants)
    scored = sorted(
        ((s, v.label) for v in platform.variants if (s := _score(v, platform.per_follower)) is not None),
        reverse=True,
    )
    if len(scored) < 2:
        return
    (best, label), (second, _) = scored[0], scored[1]
    if best == second:
        platform.winner = "tie"
        return
    platform.winner = label
    platform.margin = round((best - second) / second * 100) if second > 0 else None


async def followers_on(session: AsyncSession, platform: str, day: date, cache: dict) -> int | None:
    """The account's followers on ``day``: that day or the latest before it, else the first after."""
    key = (platform, day)
    if key not in cache:
        before = await session.scalar(
            select(AccountSnapshot.followers)
            .where(AccountSnapshot.platform == platform, AccountSnapshot.day <= day)
            .order_by(AccountSnapshot.day.desc())
            .limit(1)
        )
        if before is None:
            before = await session.scalar(
                select(AccountSnapshot.followers)
                .where(AccountSnapshot.platform == platform, AccountSnapshot.day > day)
                .order_by(AccountSnapshot.day)
                .limit(1)
            )
        cache[key] = before
    return cache[key]


async def _readings(session: AsyncSession, ids: list[int]) -> dict[int, dict[int, EngagementSnapshot]]:
    """Each post's newest reading at each checkpoint (refreshes, checkpoint 0, left out)."""
    found: dict[int, dict[int, EngagementSnapshot]] = defaultdict(dict)
    if not ids:
        return found
    for snap in (
        await session.execute(
            select(EngagementSnapshot)
            .where(EngagementSnapshot.published_post_id.in_(ids), EngagementSnapshot.checkpoint > 0)
            .order_by(EngagementSnapshot.fetched_at)
        )
    ).scalars():
        found[snap.published_post_id][snap.checkpoint] = snap
    return found


def _interactions(snap: EngagementSnapshot) -> int | None:
    values = (snap.likes, snap.reposts, snap.replies, snap.quotes)
    return None if all(v is None for v in values) else snap.interactions


async def compare(
    session: AsyncSession, test: PostTest, *, prefer: int = PREFERRED_CHECKPOINT
) -> Comparison:
    """How each version did, platform by platform, at one checkpoint for all."""
    from hub.posting.services.engagement_service import CHECKPOINTS

    entries = await variant_posts(session, test)
    comparison = Comparison(preferred=prefer, platforms=[], waiting=sum(len(e.waiting) for e in entries))
    all_posts = [p for e in entries for p in e.posts]
    readings = await _readings(session, [p.id for p in all_posts])
    comments: dict[int, int] = defaultdict(int)
    if all_posts:
        for pid, count in (
            await session.execute(
                select(PostComment.published_post_id, func.count(PostComment.id))
                .where(PostComment.published_post_id.in_([p.id for p in all_posts]), PostComment.own.is_(False))
                .group_by(PostComment.published_post_id)
            )
        ).all():
            comments[pid] = count
    follower_cache: dict = {}

    platforms = sorted({p.platform for p in all_posts})
    compared: set[str] = set()
    for platform in platforms:
        by_variant = [(e, [p for p in e.posts if p.platform == platform]) for e in entries]
        present = [(e, posts) for e, posts in by_variant if posts]
        if len(present) < 2:
            continue
        compared.update(e.variant.label for e, _ in present)
        posts_here = [p for _, posts in present for p in posts]
        checkpoint = next(
            (c for c in CHECKPOINTS if c >= prefer and all(c in readings.get(p.id, {}) for p in posts_here)),
            None,
        )
        result = PlatformResult(platform=platform, checkpoint=checkpoint, variants=[])
        for entry, posts in present:
            vr = VariantResult(entry.variant.label, entry.variant.description, posts)
            vr.comments = sum(comments[p.id] for p in posts)
            if checkpoint is not None:
                snaps = [readings[p.id][checkpoint] for p in posts]
                counted = [n for s in snaps if (n := _interactions(s)) is not None]
                vr.interactions = sum(counted) if counted else None
                views = [s.views for s in snaps if s.views is not None]
                vr.views = sum(views) if views else None
                followers = [await followers_on(session, platform, p.posted_at.date(), follower_cache) for p in posts]
                vr.followers = sum(followers) if all(followers) else None
            result.variants.append(vr)
        if checkpoint is not None:
            _decide(result)
        comparison.platforms.append(result)

    comparison.unmatched = [
        e.variant.label for e in entries if e.variant.label not in compared and e.posts
    ]
    footprints = {frozenset(p.platform for p in e.posts) for e in entries if e.posts}
    if (
        len(comparison.platforms) > 1
        and len(footprints) == 1
        and len(entries) >= 2
        and all(e.posts for e in entries)
        and all(p.ready for p in comparison.platforms)
    ):
        total = PlatformResult(platform="all", checkpoint=prefer, variants=[])
        for entry in entries:
            parts = [v for p in comparison.platforms for v in p.variants if v.label == entry.variant.label]
            vr = VariantResult(entry.variant.label, entry.variant.description, entry.posts)
            counted = [v.interactions for v in parts if v.interactions is not None]
            vr.interactions = sum(counted) if counted else None
            vr.followers = sum(v.followers for v in parts) if all(v.followers for v in parts) else None
            vr.comments = sum(v.comments for v in parts)
            total.variants.append(vr)
        _decide(total)
        comparison.total = total
    return comparison


def verdict_of(comparison: Comparison) -> dict[str, Any]:
    """The comparison as stored on a closed test and exported: numbers, not rows."""

    def platform(p: PlatformResult) -> dict[str, Any]:
        return {
            "platform": p.platform,
            "checkpoint": p.checkpoint,
            "per_follower": p.per_follower,
            "winner": p.winner,
            "margin_pct": p.margin,
            "variants": [
                {
                    "label": v.label,
                    "posts": [r.id for r in v.posts],
                    "interactions": v.interactions,
                    "views": v.views,
                    "followers": v.followers,
                    "per_1k": round(v.per_1k, 2) if v.per_1k is not None else None,
                    "comments": v.comments,
                }
                for v in p.variants
            ],
        }

    return {
        "platforms": [platform(p) for p in comparison.platforms],
        "total": platform(comparison.total) if comparison.total else None,
    }


def summary_lines(verdict: dict | None, names: dict[str, str]) -> list[str]:
    """One plain line per platform: "Bluesky: B won, +40% per 1k followers (day 7)"."""
    if not verdict:
        return []
    lines = []
    for p in verdict.get("platforms", []) + ([verdict["total"]] if verdict.get("total") else []):
        where = "All platforms" if p["platform"] == "all" else names.get(p["platform"], p["platform"])
        basis = "per 1k followers" if p.get("per_follower") else "interactions"
        day = f"day {p['checkpoint']}" if p.get("checkpoint") else "no reading"
        if p.get("winner") == "tie":
            lines.append(f"{where}: a tie ({day})")
        elif p.get("winner"):
            margin = f", +{p['margin_pct']}% {basis}" if p.get("margin_pct") is not None else f", ahead on {basis}"
            lines.append(f"{where}: {p['winner']} won{margin} ({day})")
        else:
            lines.append(f"{where}: nothing to compare yet ({day})")
    return lines


# --- Making and changing tests ------------------------------------------------------------


def check_kind(kind: str) -> str:
    if kind not in CHANGE_KINDS:
        raise TestError("Pick what the test changes.")
    return kind


async def create_test(
    session: AsyncSession,
    *,
    name: str,
    change_kind: str,
    expectation: str | None,
    variants: list[tuple[str, str | None]],
    now: datetime,
    source: str = "manual",
    external_ref: str | None = None,
) -> PostTest:
    """A test with its versions, flushed (not committed) so members can be added."""
    name = (name or "").strip()[:200]
    if not name:
        raise TestError("Give the test a name.")
    if len(variants) < 2:
        raise TestError("A test needs at least two versions.")
    test = PostTest(
        name=name,
        change_kind=check_kind(change_kind),
        expectation=(expectation or "").strip()[:2000] or None,
        source=source,
        external_ref=external_ref,
        created_at=now,
    )
    for label, description in variants:
        test.variants.append(
            PostTestVariant(label=label, description=(description or "").strip()[:300] or None)
        )
    session.add(test)
    await session.flush()
    return test


def variant_by_label(test: PostTest, label: str) -> PostTestVariant:
    for variant in test.variants:
        if variant.label == label:
            return variant
    raise TestError(f"This test has no version {label}.")


async def add_published(session: AsyncSession, test: PostTest, label: str, ids: list[int]) -> int:
    """Put live posts in a version; a post already in this test is moved, not doubled."""
    variant = variant_by_label(test, label)
    rows = list((await session.execute(select(PublishedPost.id).where(PublishedPost.id.in_(ids)))).scalars())
    if not rows:
        raise TestError("Those posts were not found.")
    # Read from the table, not ``variant.members``: on a test made in this session
    # those collections are not loaded, and loading them lazily cannot be awaited.
    existing = {
        m.published_post_id: m
        for m in (
            await session.execute(
                select(PostTestMember).where(
                    PostTestMember.test_id == test.id, PostTestMember.published_post_id.in_(rows)
                )
            )
        ).scalars()
    }
    for pid in rows:
        member = existing.get(pid)
        if member is not None:
            member.variant_id = variant.id
        else:
            session.add(PostTestMember(test_id=test.id, variant_id=variant.id, published_post_id=pid))
    await session.flush()
    return len(rows)


async def add_scheduled(session: AsyncSession, test: PostTest, label: str, scheduled_post_id: int) -> None:
    variant = variant_by_label(test, label)
    if await session.scalar(
        select(PostTestMember.id).where(
            PostTestMember.test_id == test.id, PostTestMember.scheduled_post_id == scheduled_post_id
        )
    ):
        return
    session.add(PostTestMember(test_id=test.id, variant_id=variant.id, scheduled_post_id=scheduled_post_id))
    await session.flush()


async def running_on(session: AsyncSession, platform: str, now: datetime) -> int:
    """Open tests with a post on ``platform`` going out, or gone out in the last week."""
    from hub.posting.services.posting_service import normalise_platforms

    since = now - RUNNING_WINDOW
    running: set[int] = set(
        (
            await session.execute(
                select(PostTestMember.test_id)
                .join(PostTest, PostTest.id == PostTestMember.test_id)
                .join(PublishedPost, PublishedPost.id == PostTestMember.published_post_id)
                .where(PostTest.status == "open", PublishedPost.platform == platform,
                       PublishedPost.posted_at >= since)
            )
        ).scalars()
    )
    # A post still to go out names its platforms in a JSON mapping, read here
    # rather than searched in SQL.
    for test_id, platforms in (
        await session.execute(
            select(PostTestMember.test_id, ScheduledPost.platforms)
            .join(PostTest, PostTest.id == PostTestMember.test_id)
            .join(ScheduledPost, ScheduledPost.id == PostTestMember.scheduled_post_id)
            .where(PostTest.status == "open", ScheduledPost.scheduled_time >= since)
        )
    ).all():
        if platform in normalise_platforms(platforms):
            running.add(test_id)
    return len(running)


async def check_room(session: AsyncSession, platforms: list[str], now: datetime) -> None:
    """Refuse a new test on a platform that already has the most running at once."""
    for platform in platforms:
        if await running_on(session, platform, now) >= MAX_RUNNING_PER_PLATFORM:
            name = registry.ADAPTERS[platform].display_name if platform in registry.ADAPTERS else platform
            raise TestError(
                f"{name} already has {MAX_RUNNING_PER_PLATFORM} tests running. Overlapping tests reach the same "
                "followers and muddy each other; wait for one to finish (a week after it went out)."
            )


# --- Closing ------------------------------------------------------------------------------


async def close_due(session: AsyncSession, now: datetime) -> list[int]:
    """Close every open test whose versions can now be compared; returns their ids."""
    closed = []
    open_ids = list((await session.execute(select(PostTest.id).where(PostTest.status == "open"))).scalars())
    for test_id in open_ids:
        test = await load_test(session, test_id)
        if test is None:
            continue
        comparison = await compare(session, test)
        if comparison.ready:
            test.verdict = verdict_of(comparison)
        else:
            entries = await variant_posts(session, test)
            times = [p.posted_at for e in entries for p in e.posts]
            if comparison.waiting or not times or now - max(times) < GIVE_UP_AFTER:
                continue
            test.verdict = {**verdict_of(comparison), "note": "No reading every version shares came in."}
        test.status = "closed"
        test.closed_at = now
        await session.commit()
        closed.append(test_id)
    return closed


async def recent_results(session: AsyncSession, now: datetime) -> list[PostTest]:
    """Tests closed in the last week and counted, newest first, for the dashboard."""
    return list(
        (
            await session.execute(
                select(PostTest)
                .where(
                    PostTest.status == "closed",
                    PostTest.excluded.is_(False),
                    PostTest.closed_at >= now - timedelta(days=RECENT_RESULT_DAYS),
                )
                .order_by(PostTest.closed_at.desc())
                .limit(10)
            )
        ).scalars()
    )


# --- Finding a post by its link -----------------------------------------------------------

_HOSTS = {
    "bsky.app": "bluesky",
    "threads.net": "threads",
    "threads.com": "threads",
    "instagram.com": "instagram",
    "facebook.com": "facebook",
    "fb.com": "facebook",
    "reddit.com": "reddit",
    "old.reddit.com": "reddit",
}
#: Path words that are never a post's id.
_NOT_IDS = {"posts", "post", "profile", "comments", "status", "statuses", "photo", "photos",
            "videos", "reel", "reels", "permalink", "story", "share"}
_ID = re.compile(r"[A-Za-z0-9_-]{5,}")


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    for prefix in ("www.", "m.", "mobile.", "web."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return "threads.net" if host == "threads.com" else host


def link_keys(url: str | None) -> set[str]:
    """What identifies a post in a link: the address without its query, and any ids in it."""
    if not url:
        return set()
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return set()
    path = parts.path.rstrip("/")
    keys = {f"{_host(url)}{path}"}
    for segment in path.split("/"):
        if _ID.fullmatch(segment) and segment.lower() not in _NOT_IDS:
            keys.add(f"id:{segment}")
    for name, value in parse_qsl(parts.query):
        if name in ("story_fbid", "fbid", "id") and _ID.fullmatch(value):
            keys.add(f"id:{value}")
    return keys


def row_keys(row: PublishedPost) -> set[str]:
    keys = link_keys(row.permalink)
    if row.external_id:
        ident = row.external_id
        keys.add(f"id:{ident}")
        # Bluesky's at-uri ends in the post's key; Facebook's "page_post" ends in
        # the post's own id. Only the last part: the Page's id is in every
        # Facebook link and would match them all.
        keys.add(f"id:{ident.rsplit('/', 1)[-1]}")
        keys.add(f"id:{ident.rsplit('_', 1)[-1]}")
    return keys


async def platform_of_link(session: AsyncSession, url: str) -> str:
    """Which platform a link is on; a Mastodon post is told by the account's own instance."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError as exc:
        raise TestError("That is not a link.") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise TestError("Paste the post's full address, starting https://.")
    try:
        ipaddress.ip_address(parts.hostname)
        raise TestError("Paste the post's address on the platform, not a numeric one.")
    except ValueError:
        pass
    host = _host(url)
    if host in _HOSTS:
        return _HOSTS[host]
    instance = (await registry.load_credentials(session, "mastodon")).get("instance_url") or ""
    if instance and _host(instance) == host:
        return "mastodon"
    raise TestError("That link is not on a platform this app is connected to.")


def match_link(rows, url: str) -> PublishedPost | None:
    wanted = link_keys(url)
    exact = next(iter(k for k in wanted if not k.startswith("id:")), None)
    for row in rows:
        keys = row_keys(row)
        if exact in keys:
            return row
    for row in rows:
        if wanted & row_keys(row) - {exact}:
            return row
    return None


async def find_by_link(session: AsyncSession, url: str, now: datetime, *, list_back_days: int = 365) -> PublishedPost:
    """The stored post a link points at, listing the account for it when it is not stored yet.

    A post found on the account this way is added as made by hand, exactly as the
    daily match would add it, and read once now so it has numbers to compare.
    """
    from hub.posting.services import engagement_service

    platform = await platform_of_link(session, url)
    rows = list(
        (await session.execute(select(PublishedPost).where(PublishedPost.platform == platform))).scalars()
    )
    found = match_link(rows, url)
    if found is not None:
        return found

    cls = registry.ADAPTERS.get(platform)
    adapter = cls(await registry.load_credentials(session, platform)) if cls else None
    if adapter is None or not adapter.has_credentials() or not getattr(cls, "supports_metrics", False):
        raise TestError(f"{cls.display_name if cls else platform} is not connected, so its posts cannot be looked up.")
    try:
        remote = await adapter.list_recent(now - timedelta(days=list_back_days), max_pages=20)
    except Exception as exc:  # a platform's failure is reported, never a 500
        raise TestError(f"{cls.display_name} could not be asked for the account's posts: {exc}") from exc
    finally:
        await adapter.close()
    known = {r.external_id for r in rows if r.external_id}
    report = engagement_service.RunReport()
    await engagement_service.import_remote(session, platform, remote, known, report, now=now)
    rows = list(
        (await session.execute(select(PublishedPost).where(PublishedPost.platform == platform))).scalars()
    )
    found = match_link(rows, url)
    if found is None:
        raise TestError(
            f"That post was not found among the account's {cls.display_name} posts from the last "
            f"{list_back_days} days. Is it on the account this app is connected to?"
        )
    found_id = found.id
    try:
        await engagement_service.read_one(found_id, now=now)
    except Exception:  # a reading is a bonus here; the daily pass takes one anyway
        pass
    return await session.get(PublishedPost, found_id)


async def add_link_member(session: AsyncSession, test: PostTest, label: str, url: str, now: datetime) -> PublishedPost:
    post = await find_by_link(session, url, now)
    await add_published(session, test, label, [post.id])
    return post


async def safe_commit(session: AsyncSession) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise TestError("That post is already in this test.") from exc
