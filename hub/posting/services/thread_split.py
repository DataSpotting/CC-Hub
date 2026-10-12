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
    #: For each post, the index of the part it was cut from -- a part over the
    #: limit becomes several posts, and a part's photos, topic and hashtags
    #: belong to the posts of that part.
    origins: list[int] = field(default_factory=list)
    #: Hashtags of a part's own that did not fit and were left off.
    part_tags_dropped: list[str] = field(default_factory=list)


def split_thread(
    parts: list[str],
    limit: int | None,
    length: Length,
    *,
    numbered: bool,
    tail: str | None = None,
    lead_cost: int = 0,
    end: str | None = None,
    part_tags: list[str | None] | None = None,
) -> ThreadSplit:
    """``thread_posts`` with what became of the hashtags.

    ``part_tags`` is one hashtag line (or None) per entry of ``parts``: it goes
    on the last post of that part, as far as it fits, ahead of ``tail``.

    Two rules the operator set: no post is ever only hashtags -- tags go on
    the last post as far as they fit, in order, and the rest are left off --
    and links at the ``end`` stay with words: when they do not fit on the
    last post, that post is split again so its final piece carries them.
    """
    clean = [(i, p.strip()) for i, p in enumerate(parts) if p and p.strip()]
    room = limit
    if limit is None:
        items = list(clean)
    else:
        if numbered:
            room = max(1, limit - length(_suffix(MAX_PARTS, MAX_PARTS)))
        items = [(i, piece) for i, part in clean for piece in split_text(part, room, length)]
        if lead_cost and items and length(items[0][1]) + lead_cost > room:
            first, text = items[0]
            items = [
                *((first, piece) for piece in split_text(text, max(1, room - lead_cost), length)),
                *items[1:],
            ]
    posts = [text for _, text in items]
    origins = [index for index, _ in items]

    def room_at(at: int) -> int | None:
        # The first post also carries the first link (``lead_cost``), added
        # after this split -- so what goes on it must leave that room. It is
        # easy to miss when the last post *is* the first: closing links and
        # tags were fitted against the whole limit, the post stayed one, and
        # the link then took it over (470 + 25 + 25 on Mastodon's 500).
        if room is None:
            return None
        return room - lead_cost if at == 0 else room

    if end and posts:
        joined = f"{posts[-1]}\n\n{end}"
        last_room = room_at(len(posts) - 1)
        if last_room is None or length(joined) <= last_room:
            posts[-1] = joined
        else:
            cost = length(f"x\n\n{end}") - length("x")
            pieces = split_text(posts[-1], max(1, last_room - cost), length)
            origins = [*origins[:-1], *([origins[-1]] * len(pieces))]
            posts = [*posts[:-1], *pieces[:-1], f"{pieces[-1]}\n\n{end}"]
    elif end:
        posts = [end]
        origins = [clean[0][0] if clean else 0]
    part_dropped: list[str] = []
    part_tags_on_last = False
    if part_tags and posts:
        last_of = {index: at for at, index in enumerate(origins)}
        for index, at in last_of.items():
            line_of_tags = part_tags[index] if index < len(part_tags) else None
            if not line_of_tags:
                continue
            line = ""
            stopped = False
            for tag in line_of_tags.split():
                candidate = f"{line} {tag}".strip()
                fits = room is None or length(f"{posts[at]}\n\n{candidate}") <= room_at(at)
                if not stopped and fits:
                    line = candidate
                else:
                    stopped = True
                    part_dropped.append(tag)
            if line:
                posts[at] = f"{posts[at]}\n\n{line}"
                part_tags_on_last = part_tags_on_last or at == len(posts) - 1
    added: list[str] = []
    dropped: list[str] = []
    if tail and posts:
        line = ""
        # Joins the line the last part's own tags already made, not a second one.
        joiner = " " if part_tags and part_tags_on_last else "\n\n"
        for tag in tail.split():
            candidate = f"{line} {tag}".strip()
            last_room = room_at(len(posts) - 1)
            if not dropped and (last_room is None or length(f"{posts[-1]}{joiner}{candidate}") <= last_room):
                line = candidate
                added.append(tag)
            else:
                # The first that does not fit ends the line, as on one post:
                # never "#qotd" without the "#quote" before it.
                dropped.append(tag)
        if line:
            posts[-1] = f"{posts[-1]}{joiner}{line}"
    posts = posts[:MAX_PARTS]
    origins = origins[:MAX_PARTS]
    if numbered and len(posts) > 1:
        total = len(posts)
        posts = [f"{post}{_suffix(i, total)}" for i, post in enumerate(posts, start=1)]
    return ThreadSplit(posts, added, dropped, origins, part_dropped)
