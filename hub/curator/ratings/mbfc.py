"""Media Bias/Fact Check's data API file -> rating rows.

The file is a list of dicts, one per outlet::

    {"Source": "Canary Mission", "MBFC URL": "https://...", "Bias": "Questionable",
     "Country": "USA", "Factual Reporting": "Mixed", "Media Type": "Website",
     "Source URL": "canarymission.org", "Credibility": "Low", "Source ID#": 106435,
     "Factual Score": 6.3, "Political Bias": "Right", "": ""}

"Bias" is MBFC's category and "Political Bias" its lean, kept apart because a
Questionable source still has a lean. Where the lean is blank, a "Bias" that is
itself a place on the spectrum ("Left-Center") stands in for it; a category such
as Questionable or Satire says nothing about lean and leaves it empty.

One bad record is counted and skipped, never fatal: a 10,000-outlet file with a
typo in one row should still import the other 9,999.
"""

from __future__ import annotations

import math
from collections import Counter

from hub.curator.ratings.normalise import (
    clean,
    mbfc_lean_score,
    mbfc_reliability_score,
    name_key,
    outlet_domain,
)
from hub.curator.ratings.rows import ParseResult, RatingRow

PROVIDER = "mbfc"


def _records(data: object) -> list:
    """The list of records, whether the file is the list or wraps exactly one."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        lists = [value for value in data.values() if isinstance(value, list)]
        if len(lists) == 1:
            return lists[0]
    raise ValueError("expected a JSON list of records (or an object holding exactly one list)")


def _provider_id(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str) and value.strip().isdigit():
        return str(int(value.strip()))
    return None


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def parse_mbfc(data: object) -> ParseResult:
    """Every usable record as a row. Raises ValueError only for a file of the wrong shape."""
    result = ParseResult()
    rows: dict[str, RatingRow] = {}
    for record in _records(data):
        result.seen += 1
        if not isinstance(record, dict):
            result.skipped["not an object"] += 1
            continue
        provider_id = _provider_id(record.get("Source ID#"))
        name = clean(record.get("Source"))
        if provider_id is None:
            result.skipped["no usable Source ID#"] += 1
            continue
        if name is None:
            result.skipped["no Source name"] += 1
            continue

        category = clean(record.get("Bias"))
        lean = clean(record.get("Political Bias"))
        if lean is None and mbfc_lean_score(category) is not None:
            lean = category
        reliability = clean(record.get("Factual Reporting"))
        raw_score = _number(record.get("Factual Score"))

        if provider_id in rows:
            # A record listed twice: the later one wins, as a correction would.
            result.duplicates += 1
        rows[provider_id] = RatingRow(
            provider=PROVIDER,
            provider_id=provider_id,
            outlet_name=name[:255],
            name_key=name_key(name),
            domain=outlet_domain(record.get("Source URL")),
            category=category,
            lean=lean,
            lean_score=mbfc_lean_score(lean),
            reliability=reliability,
            reliability_score=mbfc_reliability_score(reliability, raw_score),
            raw_score=raw_score,
            credibility=clean(record.get("Credibility")),
            country=clean(record.get("Country")),
            media_type=clean(record.get("Media Type")),
            source_url=clean(record.get("MBFC URL")),
        )
    result.rows = list(rows.values())
    result.skipped = Counter(result.skipped)
    return result
