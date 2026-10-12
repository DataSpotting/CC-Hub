"""Hashtags on a post: as many as the platform has room for.

``PostContent.text`` is shared by every platform, but their limits are not --
Bluesky counts 300 graphemes, Threads 500 UTF-8 bytes, Instagram 2200 -- so the
tag line is built per platform at send time, using that platform's own counter.
"""

from __future__ import annotations

import re
from collections.abc import Callable

#: What a tag may be made of: Unicode letters and digits, and underscores --
#: what ``\w`` matches, which is also what Bluesky's facet regex reads as one
#: tag. ASCII-only turned ``#Café`` into ``#Caf``.
_NON_WORD = re.compile(r"\W+")
_HASHTAG_IN_TEXT = re.compile(r"(?<!\w)#(\w+)")


def clean_tag(raw: str) -> str:
    """One hashtag body: no ``#``, letters, digits and underscores only.

    ``"#QOTD"``, ``"qotd"`` and ``" #qotd "`` are all ``"QOTD"`` / ``"qotd"``
    as typed; spaces inside a phrase are dropped, so ``"words to live by"``
    becomes ``"wordstoliveby"`` -- a hashtag cannot contain a space.
    """
    return _NON_WORD.sub("", raw.strip().lstrip("#"))


def label_hashtag(label: str | None) -> str | None:
    """A quote's label as a tag: ``"Self-Help"`` -> ``"SelfHelp"``.

    Words are capitalised so the tag reads as words (``#CivilRights``, not
    ``#civilrights``); None for no label.
    """
    if not label:
        return None
    words = re.split(r"[^0-9A-Za-z]+", label)
    tag = "".join(word[:1].upper() + word[1:] for word in words if word)
    return tag or None


def tags_to_add(text: str, tags: list[str]) -> list[str]:
    """The tags, cleaned, in order, without repeats or any already in ``text``."""
    present = {m.lower() for m in _HASHTAG_IN_TEXT.findall(text)}
    wanted: list[str] = []
    for raw in tags:
        tag = clean_tag(raw)
        if tag and tag.lower() not in present and tag.lower() not in {t.lower() for t in wanted}:
            wanted.append(tag)
    return wanted


def fit_hashtags(
    text: str,
    tags: list[str],
    *,
    length: Callable[[str], int],
    limit: int | None,
) -> str:
    """``text`` with a hashtag line added, holding as many tags as fit.

    Tags are taken in the order given and the first one that does not fit ends
    the line, so the result is predictable (never "#qotd but not #quote") and a
    short tag later on cannot jump the queue. ``length`` is the platform's own
    counter; ``limit`` None means the platform has no cap. Nothing is added --
    not even the blank line -- when not even the first tag fits.
    """
    wanted = tags_to_add(text, tags)
    line = ""
    for tag in wanted:
        candidate = f"{text}\n\n{line} #{tag}".rstrip() if line else f"{text}\n\n#{tag}"
        if limit is not None and length(candidate) > limit:
            break
        line = f"{line} #{tag}".strip()

    return f"{text}\n\n{line}" if line else text
