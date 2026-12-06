"""What the droplet's disk can safely lose.

Three kinds of file pile up under MEDIA_ROOT:

* ``generated/quote-*.jpg`` -- rendered cards. Regenerated on demand, so these
  go by age alone.
* ``uploads/*`` -- photos attached in Compose. An image post deletes its own
  once it has posted, but a post that fails and is never retried, one that is
  skipped, and every non-image post that carried a photo all leave theirs.
* ``generated/post-<id>*.jpg`` -- an image post's sendable copies.

An upload is only ever a candidate if no post that could still send it refers
to it. ``pending`` and ``processing`` posts are never touched, whatever the
file's age; ``failed`` and ``partial`` are, but only past the age cutoff,
because the retry button can revive them and a photo scheduled far ahead would
otherwise be lost.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.models import ScheduledPost

logger = logging.getLogger(__name__)

#: A post in one of these may still send its files.
ACTIVE_STATUSES = frozenset({"pending", "processing"})

#: Where Compose keeps the photo of a card still being designed, under uploads/.
PREVIEW_DIR = "previews"
PREVIEW_MAX_AGE_SECONDS = 24 * 3600

#: post-<id>.jpg, post-<id>-<n>.jpg and either of those with an -ig suffix.
_COPY_NAME = re.compile(r"^post-(\d+)(?:-\d+)?(?:-ig)?\.(?:jpg|gif)$")


@dataclass(frozen=True)
class Candidate:
    path: Path
    size: int


@dataclass
class CleanupPlan:
    cards: list[Candidate] = field(default_factory=list)
    uploads: list[Candidate] = field(default_factory=list)
    copies: list[Candidate] = field(default_factory=list)
    #: Compose previews of custom cards: the uploaded photo and the render.
    previews: list[Candidate] = field(default_factory=list)
    #: Files past the cutoff that were kept because a live post refers to them.
    protected: int = 0

    @property
    def groups(self) -> dict[str, list[Candidate]]:
        return {
            "cached cards": self.cards,
            "old uploads": self.uploads,
            "image-post copies": self.copies,
            "compose previews": self.previews,
        }

    @property
    def total(self) -> int:
        return sum(len(group) for group in self.groups.values())

    @property
    def bytes(self) -> int:
        return sum(c.size for group in self.groups.values() for c in group)


def _norm(raw: str | Path) -> str:
    return os.path.normpath(str(raw))


def _old_files(directory: Path, pattern: str, cutoff: float) -> list[tuple[Path, int]]:
    found: list[tuple[Path, int]] = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob(pattern)):
        try:
            stat = path.stat()
        except OSError:
            continue
        if path.is_file() and stat.st_mtime < cutoff:
            found.append((path, stat.st_size))
    return found


async def plan_cleanup(
    session: AsyncSession, *, days: int, now: float | None = None
) -> CleanupPlan:
    """Work out what is stale. Deletes nothing."""
    cutoff = (now if now is not None else time.time()) - days * 86400
    plan = CleanupPlan()

    plan.cards = [
        Candidate(path, size)
        for path, size in _old_files(settings.generated_dir, "quote-*.jpg", cutoff)
    ]

    # Which statuses refer to each upload. One pass over the posts that carry
    # any images, rather than a query per file.
    referenced: dict[str, set[str]] = {}
    rows = await session.execute(
        select(ScheduledPost.status, ScheduledPost.options).where(
            ScheduledPost.options.is_not(None)
        )
    )
    for status, options in rows:
        for raw in (options or {}).get("image_paths", []) or []:
            referenced.setdefault(_norm(raw), set()).add(status)

    for path, size in _old_files(settings.uploads_dir, "*", cutoff):
        statuses = referenced.get(_norm(path), set())
        if statuses & ACTIVE_STATUSES:
            plan.protected += 1
        else:
            plan.uploads.append(Candidate(path, size))

    # Previews of cards being designed in Compose. Nothing refers to them once
    # the page is closed, so they go after a day whatever ``days`` is.
    preview_cutoff = (now if now is not None else time.time()) - PREVIEW_MAX_AGE_SECONDS
    scratch = [
        *_old_files(settings.uploads_dir / PREVIEW_DIR, "*", preview_cutoff),
        *_old_files(settings.generated_dir, "preview-*.jpg", preview_cutoff),
    ]
    plan.previews = [Candidate(path, size) for path, size in scratch]

    # Sendable copies carry their post id in the name.
    old_copies = [
        (path, size, int(match.group(1)))
        for path, size in [
            *_old_files(settings.generated_dir, "post-*.jpg", cutoff),
            *_old_files(settings.generated_dir, "post-*.gif", cutoff),
        ]
        if (match := _COPY_NAME.match(path.name))
    ]
    if old_copies:
        ids = {post_id for _p, _s, post_id in old_copies}
        status_of = dict(
            (
                await session.execute(
                    select(ScheduledPost.id, ScheduledPost.status).where(
                        ScheduledPost.id.in_(ids)
                    )
                )
            ).all()
        )
        for path, size, post_id in old_copies:
            if status_of.get(post_id) in ACTIVE_STATUSES:
                plan.protected += 1
            else:
                plan.copies.append(Candidate(path, size))

    return plan


def apply_cleanup(plan: CleanupPlan) -> tuple[int, int]:
    """Delete everything in the plan. Returns (files removed, bytes freed).

    One file that will not go is logged and skipped; it must not stop the rest.
    """
    removed = freed = 0
    for group in plan.groups.values():
        for candidate in group:
            try:
                candidate.path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("Could not remove %s: %s", candidate.path, exc)
                continue
            removed += 1
            freed += candidate.size
    return removed, freed
