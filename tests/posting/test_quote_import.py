"""Bulk CSV import of quotes."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from hub.posting.models import Author, Quote
from hub.posting.services import quote_import
from hub.posting.services.quote_import import (
    ImportProblem,
    import_csv,
    match_columns,
    tidy,
)


def csv_bytes(text: str) -> bytes:
    return text.strip().encode("utf-8")


#: Shaped like the notebook's export: the three columns that matter plus the
#: derived ones it happened to leave in.
GOODREADS = """
quote,author,source,quote_chars,total_chars
Darkness cannot drive out darkness.,MLK,A Testament of Hope,35,172
Our lives begin to end the day we become silent.,MLK,,48,139
The unexamined life is not worth living.,Socrates,Apology,40,90
"""


async def count_quotes(session) -> int:
    return (await session.execute(select(func.count()).select_from(Quote))).scalar_one()


# --- column matching ---


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (["quote", "author"], {"text": "quote", "author": "author"}),
        (["text", "name"], {"text": "text", "author": "name"}),
        (["Quote", "Author Name"], {"text": "Quote", "author": "Author Name"}),
        (["body", "who"], {"text": "body", "author": "who"}),
        (["quote", "author", "book"], {"text": "quote", "author": "author", "source": "book"}),
    ],
)
def test_columns_are_matched_by_name_not_position(headers, expected):
    assert match_columns(headers) == expected


def test_matching_ignores_case_spacing_and_punctuation():
    assert match_columns(["  AUTHOR_NAME "]) == {"author": "  AUTHOR_NAME "}


def test_unrecognised_columns_are_simply_left_alone():
    mapping = match_columns(["quote", "author", "quote_chars", "total_chars"])
    assert mapping == {"text": "quote", "author": "author"}


# --- tidying ---


def test_tidy_collapses_scraped_whitespace():
    assert tidy("A   quote      here.") == "A quote here."


def test_tidy_drops_wrapping_quote_marks():
    assert tidy("“A quote.”") == "A quote."


def test_tidy_leaves_inner_punctuation_alone():
    """Straightening the author's own apostrophes would be a silent edit."""
    apostrophes = "It\u2019s fine, isn\u2019t it?"
    assert tidy(apostrophes) == apostrophes


# --- reading the file ---


async def test_a_file_without_a_quote_column_is_refused(session):
    with pytest.raises(ImportProblem) as caught:
        await import_csv(session, csv_bytes("author,source\nMLK,A book"))

    message = str(caught.value)
    assert "text" in message
    # The operator cannot fix this without being told what the file has.
    assert "author" in message and "source" in message


async def test_a_file_with_no_header_row_is_refused(session):
    with pytest.raises(ImportProblem):
        await import_csv(session, b"")


async def test_a_byte_order_mark_does_not_break_the_first_column(session):
    """A spreadsheet export leads with a BOM; left on, the first header
    becomes \\ufeffquote and matches nothing."""
    data = "﻿quote,author\nA quote.,Someone".encode()
    report = await import_csv(session, data)
    assert report.created == 1


async def test_nothing_is_written_when_the_file_cannot_be_read(session):
    with pytest.raises(ImportProblem):
        await import_csv(session, csv_bytes("nope,nothing\n1,2"))
    assert await count_quotes(session) == 0


# --- importing ---


async def test_a_goodreads_export_imports(session):
    report = await import_csv(session, csv_bytes(GOODREADS))

    assert report.total_rows == 3
    assert report.created == 3
    assert report.authors_created == 2
    assert report.malformed == 0
    assert await count_quotes(session) == 3


async def test_the_source_column_is_kept(session):
    await import_csv(session, csv_bytes(GOODREADS))
    await session.rollback()

    quote = (
        await session.execute(
            select(Quote).where(Quote.text.like("Darkness%"))
        )
    ).scalars().one()
    assert quote.source == "A Testament of Hope"


async def test_a_blank_source_is_stored_as_null_not_empty(session):
    await import_csv(session, csv_bytes(GOODREADS))
    await session.rollback()

    quote = (
        await session.execute(select(Quote).where(Quote.text.like("Our lives%")))
    ).scalars().one()
    assert quote.source is None


async def test_importing_the_same_file_twice_adds_nothing(session):
    first = await import_csv(session, csv_bytes(GOODREADS))
    second = await import_csv(session, csv_bytes(GOODREADS))

    assert first.created == 3
    assert second.created == 0
    assert second.duplicates == 3
    assert await count_quotes(session) == 3


async def test_a_duplicate_inside_one_file_is_only_added_once(session):
    data = csv_bytes(
        "quote,author\n"
        "Same words.,Someone\n"
        "Same words.,Someone\n"
    )
    report = await import_csv(session, data)

    assert report.created == 1
    assert report.duplicates == 1


async def test_whitespace_variants_of_one_quote_count_as_duplicates(session):
    """The scrape left ragged spacing, so the same quote arrives twice
    looking slightly different."""
    data = csv_bytes(
        "quote,author\n"
        "Same words.,Someone\n"
        "Same    words.,Someone\n"
    )
    report = await import_csv(session, data)
    assert report.created == 1


async def test_the_same_quote_under_two_authors_is_kept_twice(session):
    """Deduping is per author on purpose -- two people can say the same thing,
    and merging them would silently drop an attribution."""
    data = csv_bytes(
        "quote,author\n"
        "Know thyself.,Socrates\n"
        "Know thyself.,Plato\n"
    )
    report = await import_csv(session, data)
    assert report.created == 2


async def test_an_existing_author_is_reused_not_duplicated(session):
    session.add(Author(name="MLK"))
    await session.commit()

    report = await import_csv(session, csv_bytes(GOODREADS))

    assert report.authors_created == 1  # Socrates only
    names = (await session.execute(select(Author.name))).scalars().all()
    assert sorted(names) == ["MLK", "Socrates"]


async def test_an_existing_author_is_found_whatever_the_capitals(session):
    # authors.name is CITEXT, as MySQL's collation was case-insensitive: one
    # author however a file spells them, never a clash on the unique name.
    session.add(Author(name="Socrates"))
    await session.commit()

    report = await import_csv(session, b"Quote,Author\nKnow thyself.,SOCRATES\n")

    assert report.authors_created == 0 and report.created == 1
    names = (await session.execute(select(Author.name))).scalars().all()
    assert names == ["Socrates"]


# --- the author field ---


async def test_a_known_field_is_set_on_the_author(session):
    data = csv_bytes("quote,author,field\nA quote.,Someone,Philosophy")
    report = await import_csv(session, data)
    await session.rollback()

    assert report.fields_set == 1
    author = (
        await session.execute(select(Author).where(Author.name == "Someone"))
    ).scalars().one()
    assert author.field == "Philosophy"


async def test_a_field_outside_the_vocabulary_is_ignored(session):
    """A fixed list is the point: a typo must not quietly create a category
    that then never matches anything."""
    data = csv_bytes("quote,author,field\nA quote.,Someone,Philosphy")
    report = await import_csv(session, data)
    await session.rollback()

    assert report.fields_set == 0
    author = (
        await session.execute(select(Author).where(Author.name == "Someone"))
    ).scalars().one()
    assert author.field is None


# --- bad rows ---


async def test_rows_missing_a_quote_or_author_are_counted_not_fatal(session):
    data = csv_bytes(
        "quote,author\n"
        "Good one.,Someone\n"
        ",Someone\n"
        "Orphaned quote.,\n"
    )
    report = await import_csv(session, data)

    assert report.created == 1
    assert report.malformed == 2
    assert len(report.problems) == 2
    assert await count_quotes(session) == 1


async def test_an_absurd_author_name_is_rejected_rather_than_truncated(session):
    data = csv_bytes(f"quote,author\nA quote.,{'x' * 300}")
    report = await import_csv(session, data)

    assert report.created == 0
    assert report.malformed == 1
    assert await count_quotes(session) == 0


async def test_an_over_long_source_is_trimmed_to_fit(session):
    data = csv_bytes(f"quote,author,source\nA quote.,Someone,{'t' * 900}")
    await import_csv(session, data)
    await session.rollback()

    quote = (await session.execute(select(Quote))).scalars().one()
    assert len(quote.source) == quote_import.MAX_SOURCE


async def test_a_file_over_the_row_limit_is_refused(session, monkeypatch):
    monkeypatch.setattr(quote_import, "MAX_ROWS", 3)
    rows = "\n".join(f"Quote number {i}.,Someone" for i in range(10))
    with pytest.raises(ImportProblem):
        await import_csv(session, csv_bytes(f"quote,author\n{rows}"))


# --- preview ---


async def test_preview_writes_nothing(session):
    report = await import_csv(session, csv_bytes(GOODREADS), preview_only=True)

    assert report.preview_only
    assert report.created == 3
    assert await count_quotes(session) == 0
    assert (await session.execute(select(func.count()).select_from(Author))).scalar_one() == 0


async def test_preview_counts_match_what_the_real_import_does(session):
    """A preview that disagreed with the import would be worse than none."""
    dry = await import_csv(session, csv_bytes(GOODREADS), preview_only=True)
    wet = await import_csv(session, csv_bytes(GOODREADS))

    assert (dry.created, dry.duplicates, dry.authors_created) == (
        wet.created,
        wet.duplicates,
        wet.authors_created,
    )


async def test_preview_sees_duplicates_that_are_already_held(session):
    await import_csv(session, csv_bytes(GOODREADS))
    dry = await import_csv(session, csv_bytes(GOODREADS), preview_only=True)

    assert dry.created == 0
    assert dry.duplicates == 3


def test_the_summary_names_the_columns_it_used():
    report = quote_import.ImportReport(
        total_rows=2, created=2, mapping={"text": "quote", "author": "author"}
    )
    summary = report.summary()
    assert "2 row(s) read" in summary
    assert "quote → text" in summary
