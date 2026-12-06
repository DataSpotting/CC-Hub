"""Importing a provider's file: read it, check it, store it, remember when."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.collection import get_state, set_state
from hub.curator.ratings import PROVIDERS
from hub.curator.ratings.report import Summary, summarise
from hub.curator.ratings.rows import ParseResult
from hub.curator.ratings.store import StoreResult, upsert_rows
from hub.curator.timeutils import utcnow

#: A provider's ratings change slowly and are pulled from a rate-limited source,
#: so a second import inside this window needs ``--force``. Slightly under a
#: year, so "once a year" never trips on a few days' drift.
MIN_DAYS_BETWEEN_IMPORTS = 300


class ImportRefused(Exception):
    """The import did not run; the message says why and what to do."""


@dataclass
class ImportReport:
    provider: str
    parsed: ParseResult
    summary: Summary
    stored: StoreResult | None = None
    dry_run: bool = False
    notes: list[str] = field(default_factory=list)


def state_key(provider: str) -> str:
    return f"ratings_import:{provider}"


def ratings_dir() -> Path:
    """Where downloaded rating files are kept: ``ratings`` in the data folder."""
    from hub.curator.config import get_settings

    return get_settings().curator_data_dir / "ratings"


def find_file(path: Path) -> Path:
    """``path`` as given, or else in ``ratings_dir()``: in Docker the working
    folder is the app, and the files are in the data volume."""
    if path.exists() or path.is_absolute():
        return path
    kept = ratings_dir() / path
    return kept if kept.exists() else path


def load_file(path: Path) -> object:
    """The file's JSON. ``utf-8-sig`` so a Windows-saved byte-order mark is no problem."""
    path = find_file(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ImportRefused(f"Cannot read {path}: {exc.strerror or exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ImportRefused(f"{path} is not valid JSON: {exc}") from exc


async def import_file(
    session: AsyncSession,
    provider: str,
    path: Path,
    *,
    dry_run: bool = False,
    force: bool = False,
    now: datetime | None = None,
) -> ImportReport:
    """Parse ``path`` with the provider's parser and store the rows.

    A dry run reads and reports and writes nothing -- not the rows, not the
    "last imported" mark -- and is never held back by the once-a-year guard.
    """
    parser = PROVIDERS.get(provider)
    if parser is None:
        raise ImportRefused(f"Unknown provider {provider!r}; known: {', '.join(PROVIDERS)}.")
    now = now or utcnow()
    if not dry_run and not force:
        last = (await get_state(session, state_key(provider))).get("at")
        if last:
            try:
                when = datetime.fromisoformat(last)
            except ValueError:
                when = None
            if when is not None and now - when < timedelta(days=MIN_DAYS_BETWEEN_IMPORTS):
                raise ImportRefused(
                    f"{provider} was last imported {when:%Y-%m-%d}. Ratings are pulled about "
                    f"once a year; use --force to import again."
                )
    try:
        parsed = parser(load_file(path))
    except ValueError as exc:
        raise ImportRefused(f"{path}: {exc}") from exc
    report = ImportReport(provider, parsed, summarise(parsed.rows), dry_run=dry_run)
    if dry_run:
        return report
    if not parsed.rows:
        raise ImportRefused(f"{path} held no usable records; nothing was stored.")
    report.stored = await upsert_rows(session, parsed.rows, now=now)
    await set_state(
        session, state_key(provider), {"at": now.isoformat(), "file": path.name, "rows": len(parsed.rows)}
    )
    await session.commit()
    return report
