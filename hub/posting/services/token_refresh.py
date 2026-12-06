"""Keeping tokens that expire from expiring, and saying when one will.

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

from hub.posting.database import SessionLocal
from hub.posting.models import ApiCredential
from hub.posting.security import encrypt_secret
from hub.posting.services.platforms import registry
from hub.posting.services.platforms.base import PlatformAdapter, PlatformError
from hub.posting.timeutils import utcnow

logger = logging.getLogger(__name__)

REFRESH_EVERY = timedelta(days=7)
#: Warn on the dashboard once a token is this close to dying.
WARN_WITHIN = timedelta(days=14)

#: Bookkeeping kept in api_credentials.other_config, beside the plain fields.
REFRESHED_AT = "token_refreshed_at"
EXPIRES_AT = "token_expires_at"
REFRESH_ERROR = "token_refresh_error"
#: From the live check (check_tokens): when Meta was last asked, its answer.
CHECKED_AT = "token_checked_at"
NEVER_EXPIRES = "token_never_expires"
DATA_ACCESS_EXPIRES_AT = "token_data_access_expires_at"
INVALID = "token_invalid"
CHECK_FAILED = "token_check_failed"
BOOKKEEPING = (REFRESHED_AT, EXPIRES_AT, REFRESH_ERROR, CHECKED_AT, NEVER_EXPIRES,
               DATA_ACCESS_EXPIRES_AT, INVALID, CHECK_FAILED)


def refreshable(platform: str) -> bool:
    """Whether a platform's adapter has anything to renew."""
    cls = registry.adapter_class(platform)
    return cls.refresh_credentials is not PlatformAdapter.refresh_credentials


def checkable(platform: str) -> bool:
    """Whether a platform's adapter can ask when its token expires."""
    cls = registry.adapter_class(platform)
    return cls.check_token is not PlatformAdapter.check_token


def _when(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


async def refresh_due_tokens(*, now: datetime | None = None) -> dict[str, str]:
    """Renew every token that is due. Returns an outcome per platform.

    Outcomes: ``refreshed``, ``fresh`` (not due yet), ``baseline`` (first
    sighting, clock started), ``failed``. Never raises for one platform's
    sake: a failure is recorded against that platform and the rest carry on --
    whatever it is. Only PlatformError used to be caught, so one adapter
    raising anything else stopped the renewals of every platform after it,
    and the token check that follows, until the next day.
    """
    now = now or utcnow()
    outcomes: dict[str, str] = {}

    async with SessionLocal() as session:
        for platform in registry.ADAPTERS:
            if not refreshable(platform):
                continue
            try:
                outcome = await _refresh_one(session, platform, now)
            except Exception:
                logger.exception("Token refresh for %s raised", platform)
                await session.rollback()
                outcome = "failed"
            if outcome is not None:
                outcomes[platform] = outcome

    return outcomes


async def _refresh_one(session, platform: str, now: datetime) -> str | None:
    row = (
        await session.execute(
            select(ApiCredential).where(ApiCredential.platform == platform)
        )
    ).scalar_one_or_none()
    if row is None or not row.is_active:
        return None

    config = dict(row.other_config or {})
    last = _when(config.get(REFRESHED_AT))
    credentials = await registry.load_credentials(session, platform)
    adapter = registry.adapter_class(platform)(credentials)
    if not adapter.renews_token():
        # Instagram through Facebook: nothing to renew, and check_tokens
        # asks Meta for its expiry instead.
        return None

    if last is None:
        # First sighting of this token. Its age is unknown, and Meta
        # refuses to refresh one under a day old -- so start the clock
        # here and renew on the normal schedule, rather than fail on a
        # token pasted this afternoon.
        config[REFRESHED_AT] = now.isoformat()
        row.other_config = config
        await session.commit()
        return "baseline"

    if now - last < REFRESH_EVERY:
        return "fresh"

    try:
        renewed = await adapter.refresh_credentials()
    except Exception as exc:
        # The old token stays exactly where it is: a failed renewal of a
        # token with weeks left must not become an outage today.
        message = exc.message if isinstance(exc, PlatformError) else f"{type(exc).__name__}: {exc}"
        config[REFRESH_ERROR] = message[:300]
        row.other_config = config
        await session.commit()
        logger.error("Token refresh failed for %s: %s", platform, message)
        return "failed"

    if not renewed:
        return None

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
    return "refreshed"


async def check_tokens(*, now: datetime | None = None) -> dict[str, str]:
    """Ask each platform that can say when its token expires. Daily, and from
    Settings' "Check tokens now". Outcome per platform: ``ok``, ``invalid`` or
    ``failed`` (could not ask -- not a verdict on the token). As with the
    renewals, one platform's error never stops the others.
    """
    now = now or utcnow()
    outcomes: dict[str, str] = {}
    async with SessionLocal() as session:
        for platform in registry.ADAPTERS:
            if not checkable(platform):
                continue
            try:
                outcome = await _check_one(session, platform, now)
            except Exception:
                logger.exception("Token check for %s raised", platform)
                await session.rollback()
                outcome = "failed"
            if outcome is not None:
                outcomes[platform] = outcome
    return outcomes


async def _check_one(session, platform: str, now: datetime) -> str | None:
    row = (
        await session.execute(select(ApiCredential).where(ApiCredential.platform == platform))
    ).scalar_one_or_none()
    if row is None or not row.is_active:
        return None
    adapter = registry.adapter_class(platform)(await registry.load_credentials(session, platform))
    if not adapter.has_credentials():
        return None
    config = dict(row.other_config or {})
    try:
        check = await adapter.check_token()
    except Exception as exc:
        # Meta being unreachable -- or the check itself breaking -- says
        # nothing about the token; the last good answer stands.
        message = exc.message if isinstance(exc, PlatformError) else f"{type(exc).__name__}: {exc}"
        config[CHECK_FAILED] = message[:300]
        row.other_config = config
        await session.commit()
        logger.warning("Could not check the %s token: %s", platform, message)
        return "failed"
    if check is None:
        return None
    config.pop(CHECK_FAILED, None)
    config[CHECKED_AT] = now.isoformat()
    if check.valid:
        config.pop(INVALID, None)
        config[NEVER_EXPIRES] = check.expires_at is None
        if check.expires_at:
            config[EXPIRES_AT] = check.expires_at.isoformat()
        else:
            config.pop(EXPIRES_AT, None)
        if check.data_access_expires_at:
            config[DATA_ACCESS_EXPIRES_AT] = check.data_access_expires_at.isoformat()
        else:
            config.pop(DATA_ACCESS_EXPIRES_AT, None)
        outcome = "ok"
    else:
        config[INVALID] = (check.reason or "Meta says the token is no longer valid.")[:300]
        outcome = "invalid"
    row.other_config = config
    await session.commit()
    return outcome


def token_status(
    platform: str,
    other_config: dict | None,
    *,
    now: datetime | None = None,
    renews: bool | None = None,
) -> dict | None:
    """What Settings and the dashboard say about a platform's token.

    None when there is nothing to say: a platform whose tokens neither renew
    nor have been checked. ``warn`` is set when the token is dead, close to
    expiring or to losing its data access, or the last renewal failed.
    """
    renews = refreshable(platform) if renews is None else renews
    config = other_config or {}
    checked = _when(config.get(CHECKED_AT))
    if not renews and checked is None:
        return None

    now = now or utcnow()
    refreshed = _when(config.get(REFRESHED_AT))
    expires = _when(config.get(EXPIRES_AT))
    data_access = _when(config.get(DATA_ACCESS_EXPIRES_AT))
    error = config.get(REFRESH_ERROR)
    invalid = config.get(INVALID)

    def soon(when: datetime | None) -> bool:
        return when is not None and when - now < WARN_WITHIN

    return {
        "renews": renews,
        "refreshed_at": refreshed,
        "checked_at": checked,
        "expires_at": expires,
        "days_left": (expires - now).days if expires else None,
        "never_expires": bool(config.get(NEVER_EXPIRES)) and expires is None,
        "data_access_expires_at": data_access,
        "data_access_days_left": (data_access - now).days if data_access else None,
        "invalid": invalid,
        "check_failed": config.get(CHECK_FAILED),
        "error": error,
        "warn": bool(error) or bool(invalid) or soon(expires) or soon(data_access),
    }


async def statuses(session) -> dict[str, dict]:
    """Token status for every saved platform with something to say."""
    rows = (await session.execute(select(ApiCredential))).scalars().all()
    found = {}
    for row in rows:
        if not row.is_active or row.platform not in registry.ADAPTERS:
            continue
        renews = None
        if refreshable(row.platform):
            # Per token, not per platform: Instagram renews only its own logins.
            adapter = registry.adapter_class(row.platform)(await registry.load_credentials(session, row.platform))
            renews = adapter.renews_token()
        status = token_status(row.platform, row.other_config, renews=renews)
        if status is not None:
            found[row.platform] = status
    return found
