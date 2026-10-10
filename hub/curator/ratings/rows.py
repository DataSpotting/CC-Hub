"""What a provider parser hands to the store: plain data, no database."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field


@dataclass(frozen=True)
class RatingRow:
    provider: str
    provider_id: str
    outlet_name: str
    name_key: str
    domain: str | None = None
    category: str | None = None
    lean: str | None = None
    lean_score: float | None = None
    reliability: str | None = None
    reliability_score: float | None = None
    raw_score: float | None = None
    credibility: str | None = None
    country: str | None = None
    media_type: str | None = None
    source_url: str | None = None


@dataclass
class ParseResult:
    rows: list[RatingRow] = field(default_factory=list)
    #: Records looked at, including the ones skipped.
    seen: int = 0
    #: Why records were skipped, and how many for each reason.
    skipped: Counter = field(default_factory=Counter)
    #: Records whose id had already appeared in the file.
    duplicates: int = 0
