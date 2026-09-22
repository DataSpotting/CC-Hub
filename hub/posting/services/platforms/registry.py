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

from app.config import settings
from app.models import ApiCredential
from app.security import decrypt_secret
from services.platforms.base import PlatformAdapter, PlatformField
from services.platforms.bluesky import BlueskyAdapter
from services.platforms.dryrun import DryRunAdapter
from services.platforms.reddit import RedditAdapter

logger = logging.getLogger(__name__)

#: Every platform the app knows about, in the order the UI lists them.
ADAPTERS: dict[str, type[PlatformAdapter]] = {
    BlueskyAdapter.name: BlueskyAdapter,
    RedditAdapter.name: RedditAdapter,
}

#: Platforms from the spec that are not implemented yet, with the reason.
#: Shown in Settings so the roadmap is visible rather than silently missing.
PLANNED_PLATFORMS: dict[str, str] = {
    "twitter": "X API v2. Free tier allows writes but caps them at a few hundred a month.",
    "threads": "Meta Graph API. Needs a Meta app, a Business account and app review.",
    "instagram": "Meta Graph API. Also needs media served from a public HTTPS URL.",
    "facebook": "Meta Graph API. Needs a Page access token and app review.",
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


#: Which encrypted column backs each secret field, per platform.
#: The spec's credential table has fixed column names, so each adapter's
#: secrets are mapped onto them rather than adding a column per platform.
_SECRET_COLUMNS: dict[str, dict[str, str]] = {
    "bluesky": {"app_password": "access_token"},
    "reddit": {"client_secret": "api_secret", "password": "access_token"},
}


def _column_for(platform: str, field_key: str) -> str:
    return _SECRET_COLUMNS.get(platform, {}).get(field_key, "access_token")


def _check_secret_columns() -> None:
    """Every secret field needs its own column, or one silently wins.

    The fallback in ``_column_for`` is "access_token", so a platform that
    declares two secrets and forgets to map them both writes them to the same
    column: the second overwrites the first, and the failure shows up much
    later as a credential that does not work. Raised at import, where it is
    the next person's problem for a few seconds rather than the operator's in
    production.
    """
    for platform, cls in ADAPTERS.items():
        secrets = [f.key for f in cls.credential_fields if f.secret]
        columns = [_column_for(platform, key) for key in secrets]
        if len(set(columns)) != len(columns):
            clashes = {
                key: column
                for key, column in zip(secrets, columns, strict=True)
                if columns.count(column) > 1
            }
            raise RuntimeError(
                f"{platform}: secret fields share a credential column "
                f"({clashes}). Give each one its own entry in _SECRET_COLUMNS."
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
