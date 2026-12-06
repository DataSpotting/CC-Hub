"""Dry-run adapter: logs what would be sent, sends nothing.

Wraps a real adapter so validation still runs -- a post too long for Bluesky
fails in dry run exactly as it would live. That makes a dry run a genuine
rehearsal rather than a no-op that always passes.

Used when DRY_RUN is on, and as the automatic stand-in for any platform with
no stored credentials.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from hub.posting.services.platforms.base import (
    PlatformAdapter,
    PlatformField,
    PostContent,
    PostResult,
    VerifyResult,
)

logger = logging.getLogger(__name__)


class DryRunAdapter(PlatformAdapter):
    name = "dryrun"
    display_name = "Dry run"
    supports_images = True
    supports_video = True

    def __init__(
        self,
        wrapped: PlatformAdapter | None = None,
        *,
        reason: str = "DRY_RUN is enabled",
    ) -> None:
        super().__init__({})
        self.wrapped = wrapped
        self.reason = reason

        if wrapped is not None:
            # Present as the wrapped platform so the UI and logs stay truthful
            # about which platform this stands in for.
            self.name = wrapped.name
            self.display_name = f"{wrapped.display_name} (dry run)"
            self.max_text_length = wrapped.max_text_length
            self.supports_images = wrapped.supports_images
            self.max_images = wrapped.max_images
            self.supports_gif = wrapped.supports_gif
            self.uses_hashtags = wrapped.uses_hashtags
            self.topic_option = wrapped.topic_option
            self.supports_link_comment = wrapped.supports_link_comment
            self.supports_threads = wrapped.supports_threads
            self.no_link_in_first_post = wrapped.no_link_in_first_post
            self.link_in_comment_default = wrapped.link_in_comment_default
            self.supports_link_card = wrapped.supports_link_card
            self.supports_video = wrapped.supports_video
            self.requires_headline = wrapped.requires_headline
            self.credential_fields = wrapped.credential_fields
            self.post_option_fields = wrapped.post_option_fields

    def text_length(self, text: str) -> int:
        # Count as the real platform would, so a dry run fits the same tags.
        if self.wrapped is not None:
            return self.wrapped.text_length(text)
        return super().text_length(text)

    @property
    def credential_fields_for_display(self) -> tuple[PlatformField, ...]:
        return self.credential_fields

    def validate(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> None:
        # Delegate to the wrapped adapter's own validate so platform-specific
        # rules apply -- Reddit's required subreddit, Bluesky's 4-image cap.
        # Calling PlatformAdapter.validate directly would skip those overrides
        # and let a dry run pass posts a live run would reject.
        if self.wrapped is not None:
            self.wrapped.validate(content, options)
        else:
            super().validate(content, options)

    async def verify(self) -> VerifyResult:
        return VerifyResult(
            ok=True,
            detail=f"Dry run -- nothing was contacted ({self.reason}).",
            account="dry-run",
        )

    async def post(
        self, content: PostContent, options: dict[str, Any] | None = None
    ) -> PostResult:
        self.validate(content, options)

        fake_id = f"dryrun-{uuid.uuid4().hex[:12]}"
        preview = content.text.strip().replace("\n", " ")
        if len(preview) > 120:
            preview = preview[:117] + "..."

        logger.info(
            "[DRY RUN] would post to %s | title=%r | text=%r | images=%s | options=%s",
            self.name,
            content.headline,
            preview,
            [str(p) for p in content.image_paths],
            options or {},
        )

        return PostResult(
            external_id=fake_id,
            url=None,
            http_status=200,
            response={
                "dry_run": True,
                "reason": self.reason,
                "platform": self.name,
                "headline": content.headline,
                "text": content.text,
                "images": [str(p) for p in content.image_paths],
                "options": options or {},
            },
        )

    async def post_reply(
        self,
        root: PostResult,
        parent: PostResult,
        text: str,
        options: dict[str, Any] | None = None,
        images: list[Path] | None = None,
    ) -> PostResult:
        reply_id = f"dryrun-reply-{uuid.uuid4().hex[:12]}"
        logger.info(
            "[DRY RUN] would reply on %s to %s: %r | images=%s | options=%s",
            self.name, parent.external_id, text[:200], [str(p) for p in images or []], options or {},
        )
        return PostResult(
            external_id=reply_id,
            http_status=200,
            response={
                "id": reply_id,
                "dry_run": True,
                "images": [str(p) for p in images or []],
                "options": options or {},
            },
        )

    async def add_link_comment(self, result: PostResult, link: str) -> str | None:
        logger.info(
            "[DRY RUN] would comment on %s post %s with the link %s",
            self.name,
            result.external_id,
            link,
        )
        return f"dryrun-comment-{uuid.uuid4().hex[:12]}"
