"""Significant words of a headline, shared by scoring and trend matching."""

from __future__ import annotations

import re

STOPWORDS = frozenset(
    "a an and the of in on at to for vs with from by is are was be new how what why "
    "who when where today live news update".split()
)


def tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOPWORDS}
