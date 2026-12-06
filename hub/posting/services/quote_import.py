"""Bulk-loading quotes from a CSV.

The existing paste box takes one author at a time, newline-delimited, and has
nowhere to put the book a quote came from. A scrape exported from a notebook
is thousands of rows across dozens of authors with a source column, so it
would have meant fifty paste operations and throwing the source away.

Columns are matched by *header name* rather than position, so a file exported
from pandas or a spreadsheet imports without being rearranged first, and any
extra columns it happens to carry are ignored.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.models import AUTHOR_FIELDS, Author, Quote
from hub.posting.services import quote_service

logger = logging.getLogger(__name__)

#: Header spellings accepted for each meaning, compared with punctuation and
#: case stripped out, so "Author Name" and "author_name" both land.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "text": ("quote", "text", "body", "quotation"),
    "author": ("author", "authorname", "name", "who"),
    "source": ("source", "book", "work", "title", "from"),
    "field": ("field", "category", "topic", "subject"),
}

#: A guard against a pathological upload, not a considered product limit.
MAX_ROWS = 50_000
#: Matches Quote.source; a longer book title is a malformed row, not a title.
MAX_SOURCE = 500
#: Matches Author.name.
MAX_AUTHOR_NAME = 255
#: How many row-level complaints to keep. Enough to see the shape of a
#: problem without building a megabyte of strings from a broken file.
MAX_PROBLEMS = 8

_NON_ALNUM = re.compile(r"[^a-z0-9]")
_WHITESPACE = re.compile(r"\s+")


class ImportProblem(Exception):
    """The file cannot be read at all, as opposed to a bad row within it."""


@dataclass
class ImportReport:
    total_rows: int = 0
    created: int = 0
    duplicates: int = 0
    malformed: int = 0
    authors_created: int = 0
    fields_set: int = 0
    preview_only: bool = False
    mapping: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def summary(self) -> str:
        columns = ", ".join(f"{header} → {meaning}" for meaning, header in self.mapping.items())
        lead = "Preview only, nothing saved." if self.preview_only else "Imported."
        parts = [
            f"{lead} {self.total_rows} row(s) read",
            f"{self.created} new",
            f"{self.duplicates} already present",
        ]
        if self.malformed:
            parts.append(f"{self.malformed} unusable")
        if self.authors_created:
            parts.append(f"{self.authors_created} new author(s)")
        if self.fields_set:
            parts.append(f"{self.fields_set} author field(s) set")
        return ". ".join([", ".join(parts), f"Columns used: {columns}"])


def _normalise_header(header: str) -> str:
    return _NON_ALNUM.sub("", (header or "").lower())


def match_columns(headers: list[str]) -> dict[str, str]:
    """Map each meaning onto the header that supplies it.

    First match wins, so a file with both `quote` and `text` uses `quote`.
    Meanings with no matching header are simply absent from the result.
    """
    seen: dict[str, str] = {}
    for header in headers:
        key = _normalise_header(header)
        if not key:
            continue
        for meaning, aliases in COLUMN_ALIASES.items():
            if meaning not in seen and key in aliases:
                seen[meaning] = header
                break
    return seen


def tidy(value: str | None) -> str:
    """Collapse whitespace and drop wrapping quote marks.

    The scrape left runs of spaces where the page had indentation, and some
    rows still carry the curly quotes that surrounded them. Inner punctuation
    is left exactly as it is -- a card should render the author's apostrophes,
    not straightened ones.
    """
    text = _WHITESPACE.sub(" ", (value or "").replace("\xa0", " ")).strip()
    return text.strip("\u201c\u201d\u2018\u2019\"'").strip()


def _decode(data: bytes) -> str:
    # utf-8-sig first: a spreadsheet export leads with a BOM, and leaving it
    # on turns the first header into "﻿quote", which then matches nothing.
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ImportProblem(
        "Could not read that file as text. Save it as UTF-8 CSV and try again."
    )


def read_rows(data: bytes) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Parse the upload into rows plus the column mapping it resolved."""
    reader = csv.DictReader(io.StringIO(_decode(data)))

    if not reader.fieldnames:
        raise ImportProblem("That file has no header row.")

    mapping = match_columns(list(reader.fieldnames))
    missing = [m for m in ("text", "author") if m not in mapping]
    if missing:
        raise ImportProblem(
            f"Could not find a column for: {', '.join(missing)}. "
            f"The file's columns are: {', '.join(reader.fieldnames)}. "
            "Rename one, or add a header the importer knows: "
            + "; ".join(f"{m} = {'/'.join(a)}" for m, a in COLUMN_ALIASES.items())
        )

    rows = []
    for row in reader:
        rows.append(row)
        if len(rows) > MAX_ROWS:
            raise ImportProblem(
                f"That file has more than {MAX_ROWS:,} rows. Split it up."
            )

    return rows, mapping


async def import_csv(
    session: AsyncSession, data: bytes, *, preview_only: bool = False
) -> ImportReport:
    """Load quotes from CSV bytes. Idempotent: re-importing adds nothing.

    A preview run does the same reading, matching and duplicate-checking as a
    real one and then declines to write, so the numbers it reports are the
    numbers you would get.
    """
    rows, mapping = read_rows(data)
    report = ImportReport(
        total_rows=len(rows), preview_only=preview_only, mapping=mapping
    )

    text_col = mapping["text"]
    author_col = mapping["author"]
    source_col = mapping.get("source")
    field_col = mapping.get("field")

    # Group by author so each is touched once rather than per row.
    by_author: dict[str, list[tuple[str, str | None]]] = {}
    author_field: dict[str, str] = {}

    for number, row in enumerate(rows, start=2):  # row 1 is the header
        text = tidy(row.get(text_col))
        name = tidy(row.get(author_col))

        if not text or not name:
            report.malformed += 1
            if len(report.problems) < MAX_PROBLEMS:
                missing = "quote" if not text else "author"
                report.problems.append(f"Row {number}: no {missing}.")
            continue

        if len(name) > MAX_AUTHOR_NAME:
            report.malformed += 1
            if len(report.problems) < MAX_PROBLEMS:
                report.problems.append(
                    f"Row {number}: author name is {len(name)} characters."
                )
            continue

        source = tidy(row.get(source_col)) if source_col else ""
        by_author.setdefault(name, []).append((text, source[:MAX_SOURCE] or None))

        if field_col and name not in author_field:
            candidate = tidy(row.get(field_col))
            if candidate in AUTHOR_FIELDS:
                author_field[name] = candidate

    # Keyed case-folded: authors.name is CITEXT, so the IN below finds
    # "Albert Einstein" for a file's "albert einstein", and a lookup by the
    # file's own spelling would miss it and then collide on the unique name.
    existing_authors = {
        author.name.casefold(): author
        for author in (
            await session.execute(
                select(Author).where(Author.name.in_(list(by_author)))
            )
        )
        .scalars()
        .all()
    }

    # Texts already held, so a second import of the same file is a no-op.
    held: set[tuple[int, str]] = set()
    if existing_authors:
        ids = [author.id for author in existing_authors.values()]
        held = {
            (author_id, text)
            for author_id, text in (
                await session.execute(
                    select(Quote.author_id, Quote.text).where(Quote.author_id.in_(ids))
                )
            ).all()
        }

    if preview_only:
        for name, entries in by_author.items():
            author = existing_authors.get(name.casefold())
            seen: set[str] = set()
            for text, _source in entries:
                key = (author.id, text) if author else None
                if text in seen or (key is not None and key in held):
                    report.duplicates += 1
                else:
                    seen.add(text)
                    report.created += 1
            if author is None:
                report.authors_created += 1
        report.fields_set = len(author_field)
        return report

    pending: list[Quote] = []
    for name, entries in by_author.items():
        author = existing_authors.get(name.casefold())
        if author is None:
            author = await quote_service.get_or_create_author(session, name)
            report.authors_created += 1

        chosen = author_field.get(name)
        if chosen and author.field != chosen:
            author.field = chosen
            report.fields_set += 1

        for text, source in entries:
            key = (author.id, text)
            if key in held:
                report.duplicates += 1
                continue
            held.add(key)
            pending.append(
                Quote(text=text, author_id=author.id, source=source, status="active")
            )
            report.created += 1

    session.add_all(pending)
    await session.commit()

    logger.info(
        "CSV import: %d created, %d duplicates, %d unusable, %d new authors",
        report.created,
        report.duplicates,
        report.malformed,
        report.authors_created,
    )
    return report
