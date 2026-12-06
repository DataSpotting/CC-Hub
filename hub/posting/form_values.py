"""Numbers and dates typed into forms and query strings, read within bounds.

Every reader here answers "not a usable value" in a way the caller turns into a
message or a fallback -- never an exception the route did not expect. Each
helper exists because the obvious line crashed:

* ``"²".isdigit()`` is True and ``int("²")`` raises, so a superscript two (or
  any non-ASCII digit) passed the check and was a 500;
* ``float("inf")`` parses, and ``round(inf)`` raises OverflowError, which the
  ``except ValueError`` around it did not catch;
* ``9999-12-31`` is a valid date, and the day after it, or its UTC, is not.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime

#: The largest value an INT column holds (PostgreSQL's integer, as MySQL's
#: INT before it); ids and counts never exceed it.
MAX_INT = 2_147_483_647
#: Dates outside these years are not ones this app schedules or filters on,
#: and keep day arithmetic and time-zone conversion well inside datetime's range.
MIN_YEAR = 1970
MAX_YEAR = 2999

_DIGITS = re.compile(r"[0-9]{1,10}")


def digits(raw: object) -> int | None:
    """A whole number typed with ASCII digits, up to ``MAX_INT``; else None."""
    text = str(raw if raw is not None else "").strip()
    if not _DIGITS.fullmatch(text):
        return None
    value = int(text)
    return value if value <= MAX_INT else None


def finite(raw: object) -> float:
    """A number that is not infinite or NaN; ValueError otherwise."""
    value = float(raw)  # ValueError / TypeError for junk, as callers expect
    if not math.isfinite(value):
        raise ValueError(f"{raw!r} is not a finite number")
    return value


def day(raw: object) -> date | None:
    """A ``YYYY-MM-DD`` between ``MIN_YEAR`` and ``MAX_YEAR``; else None."""
    try:
        parsed = datetime.strptime(str(raw or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None
    return parsed if MIN_YEAR <= parsed.year <= MAX_YEAR else None
