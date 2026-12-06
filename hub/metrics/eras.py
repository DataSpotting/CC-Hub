"""Eras and breaks: named stretches of the channel's life, set on the Eras page.

They are labels applied when a page is drawn (README: "Eras are labels applied at query time"),
so they live in their own table and no reading refers to one. Two eras never overlap, nor two
breaks, so "which era was this day in" always has one answer; a break may sit inside an era
(a hiatus within "Revival"). An era with no end is still going.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

KINDS = {"era": "Era", "break": "Break"}
MAX_NAME, MAX_NOTE = 100, 500


@dataclass(frozen=True)
class Era:
    id: int
    kind: str
    name: str
    start: date
    end: date | None  # None: still going
    note: str

    def last_day(self, today: date) -> date:
        return self.end or today

    def overlaps(self, start: date, end: date | None) -> bool:
        return start <= (self.end or date.max) and self.start <= (end or date.max)

    def covers(self, day: date) -> bool:
        return self.start <= day <= (self.end or date.max)


async def all_eras(conn: AsyncConnection) -> list[Era]:
    rows = await conn.execute(text("SELECT id, kind, name, start_date, end_date, note FROM era ORDER BY start_date, id"))
    return [Era(r.id, r.kind, r.name, r.start_date, r.end_date, r.note or "") for r in rows]


def parse_day(value: str | None) -> date | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"“{value}” is not a date (YYYY-MM-DD).") from None


def problems(kind: str, name: str, start: date | None, end: date | None, note: str,
             others: list[Era], editing: int | None = None) -> list[str]:
    """Why this era or break cannot be saved; empty when it can."""
    out = []
    if kind not in KINDS:
        out.append("Choose era or break.")
    if not name.strip():
        out.append("Give it a name.")
    elif len(name.strip()) > MAX_NAME:
        out.append(f"The name is longer than {MAX_NAME} characters.")
    if len(note.strip()) > MAX_NOTE:
        out.append(f"The note is longer than {MAX_NOTE} characters.")
    if start is None:
        out.append("It needs a start date.")
    elif end is not None and end < start:
        out.append("It ends before it starts.")
    if not out and start is not None:
        for other in others:
            if other.id != editing and other.kind == kind and other.overlaps(start, end):
                until = f"{other.end:%b} {other.end.day}, {other.end.year}" if other.end else "still going"
                out.append(f"It overlaps the {KINDS[kind].lower()} “{other.name}” "
                           f"({other.start:%b} {other.start.day}, {other.start.year} – {until}). "
                           f"Two {KINDS[kind].lower()}s cannot share a day.")
    return out


async def save(conn: AsyncConnection, kind: str, name: str, start: date, end: date | None, note: str,
               now: datetime, editing: int | None = None) -> None:
    values = {"k": kind, "n": name.strip(), "s": start, "e": end, "note": note.strip() or None, "t": now}
    if editing is None:
        await conn.execute(text("INSERT INTO era (kind, name, start_date, end_date, note, updated_at) "
                                "VALUES (:k, :n, :s, :e, :note, :t)"), values)
    else:
        await conn.execute(text("UPDATE era SET kind = :k, name = :n, start_date = :s, end_date = :e, note = :note, "
                                "updated_at = :t WHERE id = :id"), {**values, "id": editing})


async def delete(conn: AsyncConnection, era_id: int) -> None:
    await conn.execute(text("DELETE FROM era WHERE id = :id"), {"id": era_id})
