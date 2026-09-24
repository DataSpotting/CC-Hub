"""Keeping tokens that expire from expiring.

Threads tokens last 60 days. Nothing renewed them, so a working setup would
stop posting two months in, with nothing to show why except failed posts. Each
adapter that has tokens to renew implements ``refresh_credentials``; this walks
them from the daily job and stores what comes back.

Weekly, not "just before expiry": a 60-day token refreshed every seven days has
eight weeks of slack, so a week of downtime or a failed attempt is a warning on
the Settings page rather than an outage.

No polling of its own. It runs from the scheduler's daily refill, the one
regular wake this process has.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from app.database import SessionLocal
from app.models import ApiCredential
from app.security import encrypt_secret
from app.timeutils import utcnow
from services.platforms import registry
from services.platforms.base import PlatformAdapter, PlatformError

logger = logging.getLogger(__name__)

REFRESH_EVERY = timedelta(days=7)
#: Warn on the dashboard once a token is this close to dying.
WARN_WITHIN = timedelta(days=14)

#: Bookkeeping kept in api_credentials.other_config, beside the plain fields.
REFRESHED_AT = "token_refreshed_at"
EXPIRES_AT = "token_expires_at"
REFRESH_ERROR = "token_refresh_error"
BOOKKEEPING = (REFRESHED_AT, EXPIRES_AT, REFRESH_ERROR)


def refreshable(platform: str) -> bool:
    """Whether a platform's adapter has anything to renew."""
    cls = registry.adapter_class(platform)
    return cls.refresh_credentials is not PlatformAdapter.refresh_credentials


def _when(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


async def refresh_due_tokens(*, now: datetime | None = None) -> dict[str, str]:
    """Renew every token that is due. Returns an outcome per platform.

    Outcomes: ``refreshed``, ``fresh`` (not due yet), ``baseline`` (first
    sighting, clock started), ``failed``. Never raises for one platform's
    sake: a failure is recorded against that platform and the rest carry on.
    """
    now = now or utcnow()
    outcomes: dict[str, str] = {}

    async with SessionLocal() as session:
        for platform in registry.ADAPTERS:
            if not refreshable(platform):
                continue

            row = (
                await session.execute(
                    select(ApiCredential).where(ApiCredential.platform == platform)
                )
            ).scalar_one_or_none()
            if row is None or not row.is_active:
                continue

            config = dict(row.other_config or {})
            last = _when(config.get(REFRESHED_AT))

            if last is None:
                # First sighting of this token. Its age is unknown, and Meta
                # refuses to refresh one under a day old -- so start the clock
                # here and renew on the normal schedule, rather than fail on a
                # token pasted this afternoon.
                config[REFRESHED_AT] = now.isoformat()
                row.other_config = config
                await session.commit()
                outcomes[platform] = "baseline"
                continue

            if now - last < REFRESH_EVERY:
                outcomes[platform] = "fresh"
                continue

            credentials = await registry.load_credentials(session, platform)
            adapter = registry.adapter_class(platform)(credentials)

            try:
                renewed = await adapter.refresh_credentials()
            except PlatformError as exc:
                # The old token stays exactly where it is: a failed renewal of a
                # token with weeks left must not become an outage today.
                config[REFRESH_ERROR] = exc.message[:300]
                row.other_config = config
                await session.commit()
                logger.error("Token refresh failed for %s: %s", platform, exc.message)
                outcomes[platform] = "failed"
                continue

            if not renewed:
                continue

            expires_in = renewed.pop("expires_in", None)
            fields = {f.key: f for f in registry.credential_fields(platform)}
            for key, value in renewed.items():
                field = fields.get(key)
                if field is None or not value:
                    continue
                if field.secret:
                    setattr(row, registry._column_for(platform, key), encrypt_secret(str(value)))
                else:
                    config[key] = value

            config[REFRESHED_AT] = now.isoformat()
            if expires_in:
                config[EXPIRES_AT] = (now + timedelta(seconds=int(expires_in))).isoformat()
            config.pop(REFRESH_ERROR, None)
            row.other_config = config
            await session.commit()

            logger.info("Refreshed the %s token", platform)
            outcomes[platform] = "refreshed"

    return outcomes


def token_status(platform: str, other_config: dict | None, *, now: datetime | None = None) -> dict | None:
    """What Settings and the dashboard say about a platform's token.

    None for a platform whose tokens do not expire. ``warn`` is set when the
    token is close to expiring or the last renewal failed.
    """
    if not refreshable(platform):
        return None

    now = now or utcnow()
    config = other_config or {}
    refreshed = _when(config.get(REFRESHED_AT))
    expires = _when(config.get(EXPIRES_AT))
    error = config.get(REFRESH_ERROR)

    days_left = (expires - now).days if expires else None
    return {
        "refreshed_at": refreshed,
        "expires_at": expires,
        "days_left": days_left,
        "error": error,
        "warn": bool(error) or (expires is not None and expires - now < WARN_WITHIN),
    }


async def statuses(session) -> dict[str, dict]:
    """Token status for every saved platform whose tokens expire."""
    rows = (await session.execute(select(ApiCredential))).scalars().all()
    found = {}
    for row in rows:
        if row.is_active and row.platform in registry.ADAPTERS:
            status = token_status(row.platform, row.other_config)
            if status is not None:
                found[row.platform] = status
    return found
