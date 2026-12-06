"""Each platform's verdict on a post, judged exactly as a send would shape it.

Shared by the curator's hand-off and the edit page's Check button, so "this
fits" can only ever mean one thing. The text goes through
``posting_service.shape_for_platform`` -- the link placed, the hashtags fitted,
each platform counting characters its own way -- and then the adapter's own
``validate``.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.services import content_builder, image_service, posting_service
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PlatformError, PostContent
from hub.posting.uploads import discard


async def check_platforms(
    db: AsyncSession,
    content: PostContent,
    platforms: dict[str, dict],
    *,
    require_credentials: bool,
    scratch_prefix: str,
    include_text: bool = False,
) -> dict[str, dict[str, Any]]:
    """``{platform: {"ok": bool, ...}}`` for every platform in ``platforms``.

    Photos are judged as they will be sent: a send never uses the private
    upload but a public JPEG made from it (``content_builder``), and Threads
    and Instagram refuse anything else. Those copies are named after a post,
    which may not exist yet, so throwaway ones are made under ``generated/``
    with ``scratch_prefix`` and removed again before this returns.

    ``require_credentials`` refuses a platform with nothing stored, outside a
    dry run; without it the platform is reported as a dry run instead, which is
    what a Compose post to it would really be.
    """
    if not content.image_paths:
        return await _verdicts(db, content, platforms, require_credentials, include_text)

    # An animated GIF keeps its .gif name, as the real copy does: the platforms
    # that cannot take one are judged on that.
    stand_ins = [
        settings.generated_dir
        / f"{scratch_prefix}-{uuid.uuid4().hex}-{index}{content_builder.sendable_path(Path(original)).suffix}"
        for index, original in enumerate(content.image_paths)
    ]
    try:
        for original, copy in zip(content.image_paths, stand_ins, strict=True):
            make = image_service.make_public_gif if copy.suffix == ".gif" else image_service.make_public_jpeg
            await asyncio.to_thread(make, Path(original), copy)
        stood_for = {str(o): c for o, c in zip(content.image_paths, stand_ins, strict=True)}
        return await _verdicts(
            db,
            replace(
                content,
                image_paths=stand_ins,
                thread_images=[
                    [stood_for[str(p)] for p in group if str(p) in stood_for]
                    for group in content.thread_images
                ],
            ),
            platforms, require_credentials, include_text,
        )
    finally:
        discard([str(path) for path in stand_ins])


async def _verdicts(
    db: AsyncSession,
    content: PostContent,
    platforms: dict[str, dict],
    require_credentials: bool,
    include_text: bool,
) -> dict[str, dict[str, Any]]:
    verdicts: dict[str, dict[str, Any]] = {}
    for name, options in platforms.items():
        if name not in registry.ADAPTERS:
            verdicts[name] = {"ok": False, "error": f"Unknown platform {name!r}."}
            continue
        adapter = await registry.get_adapter(db, name)
        # Under a dry run the real adapter is wrapped; its credentials still
        # say whether a live send could happen.
        real = getattr(adapter, "wrapped", None) or adapter
        no_credentials = not settings.dry_run and not real.has_credentials()
        if no_credentials and require_credentials:
            # get_adapter would quietly stand a dry run in for it, and the
            # caller would report a post as sent that went nowhere.
            verdicts[name] = {
                "ok": False,
                "error": f"{real.display_name} has no credentials stored here.",
            }
            continue

        try:
            shaped = posting_service.shape_for_platform(content, adapter, options)
        except PlatformError as exc:
            verdicts[name] = {"ok": False, "error": exc.message}
            continue
        verdict: dict[str, Any] = {
            "ok": True,
            "link_placement": shaped.link_placement,
            "length": adapter.text_length(shaped.content.text),
            "limit": adapter.max_text_length,
            "hashtags": shaped.tags_added,
        }
        if shaped.warnings:
            verdict["warnings"] = shaped.warnings
        if shaped.thread:
            # The curator shows how many posts a thread makes on each platform.
            verdict["thread"] = shaped.thread
        if include_text:
            verdict["text"] = shaped.content.text
            verdict["display_name"] = real.display_name
            verdict["dry_run"] = settings.dry_run or no_credentials
            if shaped.trim_note:
                verdict["note"] = shaped.trim_note
        try:
            adapter.validate(shaped.content, shaped.options)
            # Each later post of a thread is judged with its own photos, as the
            # adapter's rules (public address, JPEG only) apply to them too.
            for text, extra in zip(shaped.thread[1:], shaped.thread_media[1:], strict=False):
                if extra["images"]:
                    adapter.validate(
                        replace(shaped.content, text=text, image_paths=[Path(p) for p in extra["images"]]),
                        shaped.options,
                    )
        except PlatformError as exc:
            verdict.update(ok=False, error=exc.message)
        verdicts[name] = verdict
    return verdicts
