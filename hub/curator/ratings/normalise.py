"""Turning a provider's labels into this app's scales, and names into keys.

Both MBFC scales follow its published bands (mediabiasfactcheck.com's scoring
pages). Where the file carries MBFC's own number, the number is used and the
label is only the fallback: the label is the band the number falls in, and in
the operator's file a handful of labels disagree with their numbers (Beijing
Review is labelled High with 6.1, which is Mixed). A label that is blank or not
in a table here gives ``None``, never a nearest guess -- the same rule as
``scoring.parse_reply``: an invented number would be trained on later. The
import's dry run lists every label it could not map, so a new one is a
one-line addition here rather than a silent hole.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

#: Where an outlet sits from -1 (far left) to +1 (far right): the midpoint of
#: each of MBFC's bias bands, which run -10 to +10 (Extreme Left -10 to -8,
#: Left -7.9 to -5, Left-Center -4.9 to -2, Least Biased -1.9 to +1.9, and the
#: mirror). "Far" is MBFC's word for the outer part of Left/Right (+-7 and up).
MBFC_LEAN: dict[str, float] = {
    "extreme left": -0.9,
    "far left": -0.75,
    "left": -0.65,
    "left-center": -0.35,
    "least biased": 0.0,
    "center": 0.0,
    "right-center": 0.35,
    "right": 0.65,
    "far right": 0.75,
    "extreme right": 0.9,
}

#: MBFC's factual-reporting bands on its own 0 (best) to 10 (worst) number,
#: best first: (label, lowest, highest). The number is a weighted average of
#: failed fact checks (40%), sourcing (25%), transparency (25%) and one-sidedness
#: (10%), and the label is the band it lands in.
MBFC_BANDS: tuple[tuple[str, float, float], ...] = (
    ("very high", 0.0, 0.0),
    ("high", 0.1, 1.9),
    ("mostly factual", 2.0, 4.4),
    ("mixed", 4.5, 6.4),
    ("low", 6.5, 8.4),
    ("very low", 8.5, 10.0),
)

#: Upper edges with no gaps between bands (a 1.95 belongs somewhere), so a
#: number is placed by "below this edge", not by the published two-decimal ranges.
_BAND_EDGES: tuple[tuple[str, float], ...] = (
    ("very high", 1e-9),
    ("high", 2.0),
    ("mostly factual", 4.5),
    ("mixed", 6.5),
    ("low", 8.5),
)

#: Best to worst, for showing a table in a meaningful order.
MBFC_RELIABILITY_ORDER: tuple[str, ...] = tuple(label for label, _, _ in MBFC_BANDS)

#: 0 (worst) to 1 (best) for a number on MBFC's scale, where 0 is best.
def reliability_from_number(number: float) -> float:
    return round(min(max(1.0 - number / 10.0, 0.0), 1.0), 4)


#: A label alone gives the middle of its band.
MBFC_RELIABILITY: dict[str, float] = {
    label: reliability_from_number((low + high) / 2) for label, low, high in MBFC_BANDS
}


#: Each factual band as a range of ``reliability_score`` (low, high], best first.
#: The article filter and the badge both read these, so a row is always shown in
#: the band the filter finds it under. They are MBFC's band edges (2.0, 4.5, 6.5,
#: 8.5 on its 0-10 number) turned into scores (1 - n/10); 0.99999 only keeps
#: "very high" (exactly 1.0, a number of 0) apart from "high".
BAND_SCORE_RANGES: dict[str, tuple[float, float]] = {
    "very high": (0.99999, 1.0),
    "high": (0.8, 0.99999),
    "mostly factual": (0.55, 0.8),
    "mixed": (0.35, 0.55),
    "low": (0.15, 0.35),
    "very low": (-1.0, 0.15),
}


def band_for_score(score: float | None) -> str | None:
    """The factual band a ``reliability_score`` falls in, or None for no score."""
    if score is None:
        return None
    for label, (low, high) in BAND_SCORE_RANGES.items():
        if low < score <= high:
            return label
    return "very high" if score > 1.0 else "very low"


def band_for(number: float) -> str:
    """The factual label MBFC's bands give a number (clamped to 0-10)."""
    number = min(max(number, 0.0), 10.0)
    for label, edge in _BAND_EDGES:
        if number < edge:
            return label
    return "very low"


def clean(value: object) -> str | None:
    """A stripped string, or None for blank, missing or non-text values."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def label_key(label: str | None) -> str | None:
    """A label as the tables above spell it: lower case, one space, one dash."""
    if label is None:
        return None
    text = re.sub(r"[\u2010-\u2015]", "-", label.strip().lower())
    return re.sub(r"\s+", " ", text)


def mbfc_lean_score(label: str | None) -> float | None:
    key = label_key(label)
    return MBFC_LEAN.get(key) if key else None


def mbfc_reliability_score(label: str | None, number: float | None = None) -> float | None:
    """0 (worst) to 1 (best). The number wins over the label when there is one."""
    if number is not None:
        return reliability_from_number(number)
    key = label_key(label)
    return MBFC_RELIABILITY.get(key) if key else None


def domain_of(value: str | None) -> str | None:
    """The bare host of a URL or a domain written without a scheme.

    "https://www.Example.com/a?b" and "example.com" both give "example.com".
    Anything without a dot (a word, an empty string) is not a domain.
    """
    text = clean(value)
    if text is None:
        return None
    if "//" not in text:
        text = "//" + text
    try:
        host = urlsplit(text).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host if "." in host else None


def outlet_domain(value: str | None) -> str | None:
    """A rated outlet's address: the host, plus the path where it has one.

    MBFC lists some outlets as a section of a bigger site -- "cbsnews.com/dfw"
    is one Dallas station, "madison.com/wsj" one paper -- and cutting that to
    "cbsnews.com" would file the station under CBS News itself. The path is
    kept, so only an exact address (an alias) can reach such an outlet and a
    plain "cbsnews.com" feed never picks it up.
    """
    host = domain_of(value)
    if host is None:
        return None
    text = clean(value) or ""
    if "//" not in text:
        text = "//" + text
    try:
        path = urlsplit(text).path.strip("/").lower()
    except ValueError:
        path = ""
    return f"{host}/{path}" if path else host


def domain_suffixes(domain: str | None) -> list[str]:
    """A host and its parents with at least two labels: feeds.npr.org -> npr.org.

    Rated outlets are listed by their main domain while a feed is often on a
    subdomain. There is no public-suffix list here, so a "co.uk" is offered
    too; nothing is rated under it, so it matches nothing.
    """
    if not domain:
        return []
    parts = domain.split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]


def name_key(name: str | None) -> str:
    """A name two spellings of the same outlet share.

    Case, accents, punctuation and a leading "The" are dropped: "The New York
    Times" and "New York Times" agree; "NPR World" and "NPR" do not, on
    purpose -- only an exact match counts, since a near match would credit one
    outlet with another's rating.
    """
    text = unicodedata.normalize("NFKD", (name or "").lower()).encode("ascii", "ignore").decode()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    if text.startswith("the "):
        text = text[4:]
    return text
