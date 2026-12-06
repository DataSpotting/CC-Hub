"""Keys the admin page saves: encrypted in the database, used before metrics.env's.

The YouTube sign-in and the posting app's token can be replaced from the admin page
instead of editing metrics.env on the server. A saved value is encrypted with
``METRICS_SECRET_KEY`` (Fernet: AES with an HMAC, so a changed ciphertext is refused,
not misread), which lives only in metrics.env; a database dump alone does not give
the keys away. Nothing here returns or logs a value except to the code that uses it:
the page sees a fingerprint (first 12 hex digits of the SHA-256) and a length.

If a stored value cannot be read (no key, or a different one), metrics.env's value is
used and the admin page says why.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .config import Settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Managed:
    name: str  # as in metrics.env
    field: str  # the Settings attribute
    label: str
    group: str  # keys checked and saved together


MANAGED = (
    Managed("YOUTUBE_CLIENT_ID", "youtube_client_id", "Google client ID", "youtube"),
    Managed("YOUTUBE_CLIENT_SECRET", "youtube_client_secret", "Google client secret", "youtube"),
    Managed("YOUTUBE_REFRESH_TOKEN", "youtube_refresh_token", "YouTube sign-in (refresh token)", "youtube"),
    Managed("POSTING_API_TOKEN", "posting_api_token", "Posting app token (METRICS_API_TOKEN there)", "posting"),
    Managed("CURATOR_API_TOKEN", "curator_api_token", "Curator token (METRICS_API_TOKEN there)", "curator"),
)
BY_NAME = {m.name: m for m in MANAGED}
MAX_LENGTH = 2000


class VaultError(Exception):
    """A value cannot be saved or read: no key, a wrong key, or a value that makes no sense."""


def fingerprint(value: str) -> str:
    """Tells two values apart without showing either. Same as `printf %s "$value" | sha256sum | cut -c1-12`."""
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def new_key() -> str:
    return Fernet.generate_key().decode()


def _fernet(settings: Settings) -> Fernet:
    key = settings.metrics_secret_key.strip()
    if not key:
        raise VaultError("METRICS_SECRET_KEY is not set in metrics.env, so keys cannot be saved here.")
    try:
        return Fernet(key.encode())
    except ValueError as exc:
        raise VaultError("METRICS_SECRET_KEY is not a valid key; scripts/posting/gen_secrets.py makes one.") from exc


@dataclass(frozen=True)
class Stored:
    fingerprint: str
    length: int
    updated_at: datetime


async def stored(engine: AsyncEngine) -> dict[str, Stored]:
    """What is saved, by name: fingerprints and lengths, never values."""
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT name, fingerprint, length, updated_at FROM app_secret"))
        return {r.name: Stored(r.fingerprint, r.length, r.updated_at) for r in result}


def check_value(name: str, value: str) -> str:
    """The value as it will be saved, or VaultError saying what is wrong with it."""
    if name not in BY_NAME:
        raise VaultError(f"{name} cannot be saved here.")
    value = value.strip()
    if not value:
        raise VaultError(f"{BY_NAME[name].label}: nothing was entered.")
    if len(value) > MAX_LENGTH or any(c.isspace() for c in value):
        raise VaultError(f"{BY_NAME[name].label}: that does not look right (spaces or line breaks inside, or far too long).")
    return value


async def save(engine: AsyncEngine, settings: Settings, values: dict[str, str], now: datetime) -> None:
    """Saves several values in one transaction: a sign-in's parts change together or not at all."""
    f = _fernet(settings)
    rows = []
    for name, value in values.items():
        value = check_value(name, value)
        rows.append({"n": name, "c": f.encrypt(value.encode()).decode(), "f": fingerprint(value), "l": len(value), "t": now})
    async with engine.begin() as conn:
        for row in rows:
            await conn.execute(text(
                "INSERT INTO app_secret (name, ciphertext, fingerprint, length, updated_at) VALUES (:n, :c, :f, :l, :t) "
                "ON CONFLICT (name) DO UPDATE SET ciphertext = :c, fingerprint = :f, length = :l, updated_at = :t"), row)


async def forget(engine: AsyncEngine, names: list[str]) -> None:
    async with engine.begin() as conn:
        for name in names:
            await conn.execute(text("DELETE FROM app_secret WHERE name = :n"), {"n": name})


async def effective_settings(engine: AsyncEngine, settings: Settings) -> tuple[Settings, list[str]]:
    """Settings with every readable saved key in place of metrics.env's, and why any could not be read."""
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT name, ciphertext FROM app_secret"))).all()
    if not rows:
        return settings, []
    try:
        f = _fernet(settings)
    except VaultError as exc:
        problem = f"Keys saved on the admin page are not used: {exc}"
        log.error(problem)
        return settings, [problem]
    update, problems = {}, []
    for name, ciphertext in rows:
        managed = BY_NAME.get(name)
        if managed is None:
            continue
        try:
            update[managed.field] = f.decrypt(ciphertext.encode()).decode()
        except InvalidToken:
            problem = (f"{managed.label} saved on the admin page cannot be read with this METRICS_SECRET_KEY "
                       "(it was saved with another); metrics.env's is used. Save it again.")
            log.error(problem)
            problems.append(problem)
    return settings.model_copy(update=update), problems
