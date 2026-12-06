"""A read-out of what a file contains, for checking it before trusting it.

The import's dry run prints this instead of relying on a saved sample: it shows
every distinct label with its count, flags the ones no table maps, and shows the
range of the provider's own number per factual label, which is how the
direction of that number is checked rather than assumed.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from hub.curator.ratings.normalise import MBFC_RELIABILITY_ORDER, band_for, label_key
from hub.curator.ratings.rows import RatingRow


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
    #: Records with a known label but no usable number: scored from the label alone.
    label_only: int = 0
    #: (label, band its number gives) -> how many records.
    band_pairs: Counter = field(default_factory=Counter)
    #: (outlet, label, number, band its number gives), the furthest off first.
    band_disagreements: list[tuple[str, str, float, str]] = field(default_factory=list)


def _direction(means: dict[str, float]) -> str:
    best = next((means[k] for k in MBFC_RELIABILITY_ORDER if k in means), None)
    worst = next((means[k] for k in reversed(MBFC_RELIABILITY_ORDER) if k in means), None)
    if best is None or worst is None or best == worst:
        return "not enough data to tell"
    low_is_good = best < worst
    return (
        "lower number = more reliable" if low_is_good else "higher number = more reliable"
    ) + f" (mean {best:.1f} for the best label present, {worst:.1f} for the worst)"


def _rank(label: str) -> int:
    return MBFC_RELIABILITY_ORDER.index(label_key(label) or "")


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
            # The number is MBFC's measurement and the label the band it lands
            # in, so a label that is not the number's band is a stale one.
            label, implied = label_key(row.reliability), band_for(row.raw_score)
            if label in MBFC_RELIABILITY_ORDER and label != implied:
                out.band_pairs[(label, implied)] += 1
                out.band_disagreements.append(
                    (row.outlet_name, row.reliability, row.raw_score, implied)
                )
        elif row.reliability and label_key(row.reliability) in MBFC_RELIABILITY_ORDER:
            out.label_only += 1
    out.band_disagreements.sort(key=lambda d: (-abs(_rank(d[3]) - _rank(d[1])), d[0]))
    out.score_ranges = {
        label: (len(nums), min(nums), max(nums)) for label, nums in values.items()
    }
    out.direction = _direction({label: sum(n) / len(n) for label, n in values.items()})
    return out
