# ruff: noqa: RUF001  -- the look-alike characters below are the whole point
"""Searching the quote pool the way people actually type.

``LIKE '%term%'`` on two columns was fine until the pool held thousands of
quotes pasted from anywhere: a ``%`` or ``_`` typed into the box acted as a
wildcard, a straight apostrophe missed a curly one (Wikiquote mixes both), and the words had
to sit next to each other in that order. This parses the box into:

* words -- every one must match somewhere, in any order
* ``"exact phrases"``
* ``-excluded`` words or phrases
* a quote id, from ``#123`` or a bare number

and matches each against the quote text, the author's name and field, and the
quote's source. Still plain ``LIKE``, not FULLTEXT: that ignores words under
three letters and stop words and matches whole words only, which makes partial
typing feel broken, and a few tens of thousands of rows do not need it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import ColumnElement, and_, func, not_, or_

from hub.posting.models import Author, Quote

#: The typographic variants normalised on both the query and the stored text,
#: so a straight apostrophe finds a curly one and the reverse.
_FOLD = (
    ("’", "'"),
    ("‘", "'"),
    ("“", '"'),
    ("”", '"'),
    ("–", "-"),
    ("—", "-"),
    (" ", " "),
)

_TOKEN = re.compile(r'(-?)"([^"]*)"|(-?)(\S+)')
_ESCAPE = "\\"


@dataclass
class Search:
    terms: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    #: A number typed on its own (or ``#123``) also matches that quote's id.
    ids: dict[str, int] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.terms or self.excluded)


def fold(text: str) -> str:
    """Typographic quotes and dashes to plain ones, spaces collapsed."""
    for old, new in _FOLD:
        text = text.replace(old, new)
    return " ".join(text.split())


def parse_query(raw: str | None) -> Search:
    """Split what was typed into words, phrases and exclusions."""
    search = Search()
    for match in _TOKEN.finditer(fold(raw or "")):
        if match.group(2) is not None:
            negated, text = match.group(1) == "-", match.group(2)
        else:
            negated, text = match.group(3) == "-", match.group(4)
            # A stray or unbalanced quote mark is not part of the word.
            text = text.strip('"')

        text = text.strip()
        if not text:
            continue

        if negated:
            search.excluded.append(text)
            continue

        if text == "-":
            continue  # a lone dash is punctuation, not a term

        # A number, with or without "#", also matches that quote's id.
        digits = text.lstrip("#")
        if digits.isdigit():
            search.ids[text] = int(digits)
        search.terms.append(text)
    return search


def escape_like(term: str) -> str:
    """Make ``%``, ``_`` and ``\\`` in what was typed match themselves."""
    return (
        term.replace(_ESCAPE, _ESCAPE * 2)
        .replace("%", _ESCAPE + "%")
        .replace("_", _ESCAPE + "_")
    )


def _folded(column: ColumnElement) -> ColumnElement:
    """The stored side with the same folding the query gets."""
    expression = column
    for old, new in _FOLD:
        expression = func.replace(expression, old, new)
    return expression


def _match(term: str, search: Search) -> ColumnElement[bool]:
    pattern = f"%{escape_like(term)}%"
    columns = (
        _folded(Quote.text),
        _folded(Author.name),
        _folded(func.coalesce(Quote.source, "")),
        _folded(func.coalesce(Author.field, "")),
    )
    # unaccent + ILIKE: MySQL's utf8mb4_unicode_ci matched regardless of case
    # and accents ("cafe" found "Café"), and the search is built on that.
    clauses = [
        func.unaccent(column).ilike(func.unaccent(pattern), escape=_ESCAPE)
        for column in columns
    ]

    quote_id = search.ids.get(term)
    if quote_id is not None:
        clauses.append(Quote.id == quote_id)
    return or_(*clauses)


def conditions(search: Search) -> list[ColumnElement[bool]]:
    """WHERE conditions for a parsed search. Needs ``Author`` joined."""
    result: list[ColumnElement[bool]] = [_match(term, search) for term in search.terms]
    if search.excluded:
        result.append(and_(*[not_(_match(term, Search())) for term in search.excluded]))
    return result
