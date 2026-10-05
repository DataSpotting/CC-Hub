"""Turning a thread's parts into the posts one platform will get.

The operator writes the parts; each platform has its own limit and its own way
of counting (Bluesky graphemes, Threads UTF-8 bytes, Mastodon links as 23), so
a part that fits Mastodon may be two posts on Bluesky. A part over the limit is
split again -- at paragraph, then sentence, then word boundaries, and only a
single word longer than the whole limit is cut mid-word -- and never trimmed:
the words the operator wrote all go out.

Numbering ("1/5") is added after splitting, since the count is only known
then; room for the widest suffix is kept free while splitting.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

#: The space after a sentence end: punctuation, maybe a closing quote or
#: bracket. Only the space is consumed, so the quote stays with its sentence.
_END = "[.!?\u2026]"
_CLOSE = "[\"')\\]\u201d\u2019]"
_SENTENCE = re.compile(rf"(?:(?<={_END})|(?<={_END}{_CLOSE}))\s+")
#: The longest numbering suffix this reserves room for: " 999/999".
MAX_PARTS = 999

Length = Callable[[str], int]


def _pack(pieces: list[str], joiner: str, limit: int, length: Length) -> list[str]:
    """Greedily join pieces while they fit; a piece that alone is too long is
    passed on as it is, for the next, finer split."""
    out: list[str] = []
    current = ""
    for piece in pieces:
        candidate = f"{current}{joiner}{piece}" if current else piece
        if length(candidate) <= limit:
            current = candidate
            continue
        if current:
            out.append(current)
        current = piece
    if current:
        out.append(current)
    return out


def _hard_cut(text: str, limit: int, length: Length) -> list[str]:
    """Cut one over-long word into pieces that fit, a character at a time."""
    out: list[str] = []
    current = ""
    for char in text:
        if current and length(current + char) > limit:
            out.append(current)
            current = char
        else:
            current += char
    if current:
        out.append(current)
    return out


def split_text(text: str, limit: int, length: Length) -> list[str]:
    """``text`` as pieces that each fit ``limit``, keeping every word."""
    text = text.strip()
    if not text:
        return []
    if length(text) <= limit:
        return [text]

    levels: list[tuple[Callable[[str], list[str]], str]] = [
        (lambda t: [p.strip() for p in re.split(r"\n\s*\n", t) if p.strip()], "\n\n"),
        (lambda t: [s.strip() for s in t.splitlines() if s.strip()], "\n"),
        (lambda t: [s.strip() for s in _SENTENCE.split(t) if s.strip()], " "),
        (lambda t: t.split(), " "),
    ]

    def split(chunk: str, depth: int) -> list[str]:
        if length(chunk) <= limit:
            return [chunk]
        if depth == len(levels):
            return _hard_cut(chunk, limit, length)
        cutter, joiner = levels[depth]
        pieces = cutter(chunk)
        if len(pieces) <= 1:
            return split(chunk, depth + 1)
        out: list[str] = []
        for packed in _pack(pieces, joiner, limit, length):
            out.extend(split(packed, depth + 1))
        return out

    return split(text, 0)


def _suffix(index: int, total: int) -> str:
    return f" {index}/{total}"


def thread_posts(
    parts: list[str],
    limit: int | None,
    length: Length,
    *,
    numbered: bool,
    tail: str | None = None,
    lead_cost: int = 0,
    end: str | None = None,
) -> list[str]:
    """The posts one platform gets for a thread written as ``parts``.

    With no limit every part is one post. Numbering reserves room for the
    widest suffix there can be, so a suffix can never push a post over --
    a few characters spare, rather than a count that changes the split that
    changes the count. ``lead_cost`` is room kept free on the first post for
    a link added to it afterwards. ``end`` (links) closes the last post and
    ``tail`` (a hashtag line) follows it; see ``split_thread``.
    """
    return split_thread(parts, limit, length, numbered=numbered, tail=tail,
                        lead_cost=lead_cost, end=end).posts


@dataclass
class ThreadSplit:
    posts: list[str]
    #: Hashtags from ``tail`` that made it onto the last post, and those left off.
    tags_added: list[str] = field(default_factory=list)
    tags_dropped: list[str] = field(default_factory=list)


def split_thread(
    parts: list[str],
    limit: int | None,
    length: Length,
    *,
    numbered: bool,
    tail: str | None = None,
    lead_cost: int = 0,
    end: str | None = None,
) -> ThreadSplit:
    """``thread_posts`` with what became of the hashtags.

    Two rules the operator set: no post is ever only hashtags -- tags go on
    the last post as far as they fit, in order, and the rest are left off --
    and links at the ``end`` stay with words: when they do not fit on the
    last post, that post is split again so its final piece carries them.
    """
    clean = [p.strip() for p in parts if p and p.strip()]
    room = limit
    if limit is None:
        posts = clean
    else:
        if numbered:
            room = max(1, limit - length(_suffix(MAX_PARTS, MAX_PARTS)))
        posts = [piece for part in clean for piece in split_text(part, room, length)]
        if lead_cost and posts and length(posts[0]) + lead_cost > room:
            posts = [*split_text(posts[0], max(1, room - lead_cost), length), *posts[1:]]
    if end and posts:
        joined = f"{posts[-1]}\n\n{end}"
        if room is None or length(joined) <= room:
            posts[-1] = joined
        else:
            cost = length(f"x\n\n{end}") - length("x")
            pieces = split_text(posts[-1], max(1, room - cost), length)
            posts = [*posts[:-1], *pieces[:-1], f"{pieces[-1]}\n\n{end}"]
    elif end:
        posts = [end]
    added: list[str] = []
    dropped: list[str] = []
    if tail and posts:
        line = ""
        for tag in tail.split():
            candidate = f"{line} {tag}".strip()
            if not dropped and (room is None or length(f"{posts[-1]}\n\n{candidate}") <= room):
                line = candidate
                added.append(tag)
            else:
                # The first that does not fit ends the line, as on one post:
                # never "#qotd" without the "#quote" before it.
                dropped.append(tag)
        if line:
            posts[-1] = f"{posts[-1]}\n\n{line}"
    posts = posts[:MAX_PARTS]
    if numbered and len(posts) > 1:
        total = len(posts)
        posts = [f"{post}{_suffix(i, total)}" for i, post in enumerate(posts, start=1)]
    return ThreadSplit(posts, added, dropped)
