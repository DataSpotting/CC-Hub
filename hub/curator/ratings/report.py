"""A read-out of what a file contains, for checking it before trusting it.

The import's dry run prints this instead of relying on a saved sample: it shows
every distinct label with its count, flags the ones no table maps, and shows the
range of the provider's own number per factual label, which is how the
direction of that number is checked rather than assumed.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from curator.ratings.normalise import MBFC_RELIABILITY_ORDER, label_key
from curator.ratings.rows import RatingRow


@dataclass
class Summary:
    rows: int = 0
    with_domain: int = 0
    categories: Counter = field(default_factory=Counter)
    leans: Counter = field(default_factory=Counter)
    reliabilities: Counter = field(default_factory=Counter)
    credibilities: Counter = field(default_factory=Counter)
    #: Labels present in the file that no mapping covers, with their counts.
    unmapped_leans: Counter = field(default_factory=Counter)
    unmapped_reliabilities: Counter = field(default_factory=Counter)
    #: reliability label -> (count, lowest, highest) of the provider's number.
    score_ranges: dict[str, tuple[int, float, float]] = field(default_factory=dict)
    #: What the numbers say about their own direction, in words.
    direction: str = "not enough data to tell"


def _direction(means: dict[str, float]) -> str:
    best = next((means[k] for k in MBFC_RELIABILITY_ORDER if k in means), None)
    worst = next((means[k] for k in reversed(MBFC_RELIABILITY_ORDER) if k in means), None)
    if best is None or worst is None or best == worst:
        return "not enough data to tell"
    low_is_good = best < worst
    return (
        "lower number = more reliable" if low_is_good else "higher number = more reliable"
    ) + f" (mean {best:.1f} for the best label present, {worst:.1f} for the worst)"


def summarise(rows: list[RatingRow]) -> Summary:
    out = Summary(rows=len(rows))
    values: dict[str, list[float]] = {}
    for row in rows:
        if row.domain:
            out.with_domain += 1
        out.categories[row.category or "(blank)"] += 1
        out.leans[row.lean or "(blank)"] += 1
        out.reliabilities[row.reliability or "(blank)"] += 1
        out.credibilities[row.credibility or "(blank)"] += 1
        if row.lean and row.lean_score is None:
            out.unmapped_leans[row.lean] += 1
        if row.reliability and row.reliability_score is None:
            out.unmapped_reliabilities[row.reliability] += 1
        if row.reliability and row.raw_score is not None:
            values.setdefault(label_key(row.reliability) or "", []).append(row.raw_score)
    out.score_ranges = {
        label: (len(nums), min(nums), max(nums)) for label, nums in values.items()
    }
    out.direction = _direction({label: sum(n) / len(n) for label, n in values.items()})
    return out
