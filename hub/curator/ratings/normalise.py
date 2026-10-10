"""Turning a provider's labels into this app's scales, and names into keys.

The scales are ordinal ranks, not measurements: "Mixed" being 0.4 says it sits
between Mostly Factual and Low, nothing more. A label that is blank or not in a
table here gives ``None``, never a nearest guess -- the same rule as
``scoring.parse_reply``: an invented number would be trained on later. The
import's dry run lists every label it could not map, so a new one is a
one-line addition here rather than a silent hole.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

#: -2 far left to +2 far right. "Least Biased" is MBFC's name for the middle.
MBFC_LEAN: dict[str, float] = {
    "left": -2.0,
    "left-center": -1.0,
    "least biased": 0.0,
    "center": 0.0,
    "right-center": 1.0,
    "right": 2.0,
}

#: MBFC's six factual-reporting labels, evenly spaced from best to worst.
MBFC_RELIABILITY: dict[str, float] = {
    "very high": 1.0,
    "high": 0.8,
    "mostly factual": 0.6,
    "mixed": 0.4,
    "low": 0.2,
    "very low": 0.0,
}

#: Best to worst, for showing a table in a meaningful order.
MBFC_RELIABILITY_ORDER: tuple[str, ...] = tuple(MBFC_RELIABILITY)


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


def mbfc_reliability_score(label: str | None) -> float | None:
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
