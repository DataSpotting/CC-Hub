"""Adapter registry.

One place that knows which platforms exist, how to load their credentials, and
when to substitute the dry-run adapter. Adding a platform means writing the
module and adding one line to ``ADAPTERS``.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.models import ApiCredential
from hub.posting.security import decrypt_secret
from hub.posting.services.platforms.base import PlatformAdapter, PlatformField
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.instagram import InstagramAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.services.platforms.reddit import RedditAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter

logger = logging.getLogger(__name__)

#: Every platform the app knows about, in the order the UI lists them.
ADAPTERS: dict[str, type[PlatformAdapter]] = {
    BlueskyAdapter.name: BlueskyAdapter,
    FacebookAdapter.name: FacebookAdapter,
    InstagramAdapter.name: InstagramAdapter,
    MastodonAdapter.name: MastodonAdapter,
    RedditAdapter.name: RedditAdapter,
    ThreadsAdapter.name: ThreadsAdapter,
}

#: Platforms from the spec that are not implemented yet, with the reason.
#: Shown in Settings so the roadmap is visible rather than silently missing.
PLANNED_PLATFORMS: dict[str, str] = {
    "twitter": "X API v2. Free tier allows writes but caps them at a few hundred a month.",
    "tiktok": "Content Posting API. Unaudited apps can only post privately.",
    "youtube": "YouTube Data API. OAuth plus a quota of roughly 6 uploads a day.",
}


def platform_names() -> list[str]:
    return list(ADAPTERS)


def adapter_class(platform: str) -> type[PlatformAdapter]:
    try:
        return ADAPTERS[platform]
    except KeyError:
        raise ValueError(f"Unknown platform: {platform!r}") from None


def credential_fields(platform: str) -> tuple[PlatformField, ...]:
    return adapter_class(platform).credential_fields


def post_option_fields(platform: str) -> tuple[PlatformField, ...]:
    return adapter_class(platform).post_option_fields


def tightest_text_limit(platforms) -> int | None:
    """The smallest character cap among these platforms, or None if none caps.

    Used to keep the rotation from picking a quote one of the targets is
    certain to reject. Reads the class attribute rather than a configured
    instance, so a Mastodon server that allows more than 500 is still treated
    as 500 -- conservative, and the alternative is loading credentials just to
    choose a quote.
    """
    limits = []
    for name in platforms:
        try:
            cap = adapter_class(name).max_text_length
        except ValueError:
            continue  # An unknown platform caps nothing.
        if cap is not None:
            limits.append(cap)
    return min(limits) if limits else None


def text_caps(platforms) -> dict[str, int | None]:
    """``max_chars`` and ``max_bytes`` for the quote rotation, as keywords.

    Most platforms count characters; Threads counts UTF-8 bytes, where the
    curly quotes and em-dash around a quote cost three each. A quote that fits
    500 characters but not 500 bytes was picked, refused at send time, and --
    never marked used -- picked again at every fire.
    """
    byte_limits = []
    for name in platforms:
        try:
            cls = adapter_class(name)
        except ValueError:
            continue
        if cls.counts_bytes and cls.max_text_length is not None:
            byte_limits.append(cls.max_text_length)
    return {
        "max_chars": tightest_text_limit(platforms),
        "max_bytes": min(byte_limits) if byte_limits else None,
    }


async def load_credentials(session: AsyncSession, platform: str) -> dict[str, Any]:
    """Decrypt the stored credentials for one platform.

    Returns {} when nothing is stored or the row is inactive. Secret fields
    that fail to decrypt (a rotated key) are omitted, so the adapter reports
    them as missing rather than trying a broken value.
    """
    row = (
        await session.execute(
            select(ApiCredential).where(ApiCredential.platform == platform)
        )
    ).scalar_one_or_none()

    if row is None or not row.is_active:
        return {}

    fields = {f.key: f for f in credential_fields(platform)}
    stored = {
        "access_token": row.access_token,
        "refresh_token": row.refresh_token,
        "consumer_key": row.consumer_key,
        "consumer_secret": row.consumer_secret,
        "api_key": row.api_key,
        "api_secret": row.api_secret,
    }

    values: dict[str, Any] = {}

    # Non-secret settings live in other_config as plaintext.
    for key, value in (row.other_config or {}).items():
        if value not in (None, ""):
            values[key] = value

    # Secrets live in the encrypted columns, mapped by COLUMN_FOR_FIELD.
    for key, field in fields.items():
        if not field.secret:
            continue
        column = _column_for(platform, key)
        ciphertext = stored.get(column)
        if not ciphertext:
            continue
        plaintext = decrypt_secret(ciphertext)
        if plaintext is None:
            logger.error(
                "Credential %s.%s could not be decrypted; treating it as unset.",
                platform,
                key,
            )
            continue
        values[key] = plaintext

    return values


#: The encrypted columns on api_credentials a secret may be stored in.
SECRET_COLUMNS = frozenset(
    {
        "access_token",
        "refresh_token",
        "consumer_key",
        "consumer_secret",
        "api_key",
        "api_secret",
    }
)

#: Which encrypted column backs each secret field, per platform.
#: The spec's credential table has fixed column names, so each adapter's
#: secrets are mapped onto them rather than adding a column per platform.
#: Every secret field of every registered adapter must appear here, and no two
#: may share a column -- see _check_secret_columns.
_SECRET_COLUMNS: dict[str, dict[str, str]] = {
    "bluesky": {"app_password": "access_token"},
    "facebook": {"page_access_token": "access_token", "app_secret": "api_secret"},
    "instagram": {"access_token": "access_token", "app_secret": "api_secret"},
    "mastodon": {"access_token": "access_token"},
    "reddit": {"client_secret": "api_secret", "password": "access_token"},
    "threads": {"access_token": "access_token"},
}


def _column_for(platform: str, field_key: str) -> str:
    """Which encrypted column backs one secret field.

    Deliberately no default. An unmapped field used to fall back to
    ``access_token``, so an adapter with two unmapped secrets silently wrote
    the second over the first and stored one working credential and one that
    was gone -- which surfaces much later as an authentication failure with no
    obvious cause. ``_check_secret_columns`` makes this unreachable for a
    registered adapter.
    """
    return _SECRET_COLUMNS[platform][field_key]


def _check_secret_columns() -> None:
    """Fail at import if an adapter's secrets are not mapped to their own columns.

    Adding a platform is the moment this goes wrong, and the damage is silent
    and delayed, so it is worth catching at startup rather than in production.
    """
    for platform, cls in ADAPTERS.items():
        mapping = _SECRET_COLUMNS.get(platform, {})
        secrets = [f.key for f in cls.credential_fields if f.secret]

        unmapped = [key for key in secrets if key not in mapping]
        if unmapped:
            raise RuntimeError(
                f"{platform}: secret field(s) {unmapped} have no entry in "
                "_SECRET_COLUMNS. Give each one its own encrypted column in "
                "services/platforms/registry.py."
            )

        columns = [mapping[key] for key in secrets]
        if len(set(columns)) != len(columns):
            clashes = {
                key: column
                for key, column in zip(secrets, columns, strict=True)
                if columns.count(column) > 1
            }
            raise RuntimeError(
                f"{platform}: secret fields share a credential column "
                f"({clashes}); the second would overwrite the first. Give "
                "each one its own entry in _SECRET_COLUMNS."
            )

        unknown = sorted(set(columns) - SECRET_COLUMNS)
        if unknown:
            raise RuntimeError(
                f"{platform}: _SECRET_COLUMNS names column(s) {unknown}, which "
                "do not exist on api_credentials."
            )


_check_secret_columns()



def secret_column_map(platform: str) -> dict[str, str]:
    return dict(_SECRET_COLUMNS.get(platform, {}))


async def get_adapter(
    session: AsyncSession,
    platform: str,
    *,
    force_dry_run: bool = False,
) -> PlatformAdapter:
    """Build the adapter to use for one platform right now.

    Returns a DryRunAdapter -- wrapping the real one, so validation still
    applies -- when DRY_RUN is set, when the caller asks for a dry run, or when
    no usable credentials are stored. That last case is deliberate: a missing
    credential should show up as a clearly-labelled dry run in the log rather
    than a cryptic failure.
    """
    cls = adapter_class(platform)
    credentials = await load_credentials(session, platform)
    real = cls(credentials)

    if force_dry_run:
        return DryRunAdapter(real, reason="dry run requested for this post")

    if settings.dry_run:
        return DryRunAdapter(real, reason="DRY_RUN is enabled")

    if not real.has_credentials():
        return DryRunAdapter(real, reason="no credentials stored for this platform")

    return real


async def credential_status(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """Per-platform summary for the Settings page."""
    summary: dict[str, dict[str, Any]] = {}
    for platform, cls in ADAPTERS.items():
        credentials = await load_credentials(session, platform)
        adapter = cls(credentials)
        configured = adapter.has_credentials()
        summary[platform] = {
            "display_name": cls.display_name,
            "configured": configured,
            "notes": cls.notes,
            "fields": cls.credential_fields,
            # Which non-secret values to redisplay in the form. Deliberately
            # not called "values": Jinja would resolve p.values to dict.values.
            "field_values": {
                f.key: credentials.get(f.key, "")
                for f in cls.credential_fields
                if not f.secret
            },
            # Which secrets exist, without revealing them.
            "secrets_set": {
                f.key: bool(credentials.get(f.key))
                for f in cls.credential_fields
                if f.secret
            },
        }
    return summary
