"""A thread written as one text: "---" lines between the posts.

The curator's draft box, Compose and the post edit page all read threads this way, so a thread
can be typed or pasted as one piece of text that reads naturally. A line of three or more
hyphens alone -- or an em or en dash alone, which autocorrect makes of them -- ends a post. A
line at the top of a post may set something for that post alone: ``@photo 2`` / ``@photos 1,3``
(numbers of the attached photos), ``@tags #a #b``, ``@topic Economy`` (Threads). Those lines are
not words and are never sent.

A lone post is sent as typed: its first line is not read as a directive, because "@Photos from
the scene..." is words and dropping it unseen sent a post the operator did not write.
``stray_directive`` says when that line is plainly a directive left behind, so it is asked
about instead. Problems are said, never healed.

Posting (``services/thread_marks.py``) and the curator (``curator/threads.py``) each had a copy
of this until phase 5; the curator keeps only its own thread settings and link-marker checks.
"""

from __future__ import annotations

import re
from typing import Any

#: Three or more hyphens alone on a line -- or a dash that autocorrect made of them (Word and
#: phones turn "---" into an em dash).
SPLIT = re.compile(r"^[ \t]*(?:-{3,}|[\u2013\u2014]+)[ \t]*$", re.MULTILINE)
DIRECTIVE = re.compile(r"^[ \t]*@(photos?|tags?|hashtags?|topic)\b[ \t:]*(.*?)[ \t]*$", re.IGNORECASE)
#: Threads' rules for a topic tag.
MAX_TOPIC = 50
TOPIC_FORBIDDEN = "#.&"
MAX_PARTS = 25
MAX_TAGS = 15
_NON_WORD = re.compile(r"\W+")


def normalise(text: str | None) -> str:
    """Line breaks as \\n. A browser submits a textarea's as \\r\\n (the HTML rule for forms),
    and a "---" line then ends in a \\r that the split must not trip over -- it did, and no
    thread was ever seen."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def parse_tags(raw: str) -> list[str]:
    """Tags typed after ``@tags``: separated by spaces or commas, ``#`` optional, letters,
    digits and underscores only, de-duplicated (any case) in the order typed."""
    seen: set[str] = set()
    tags: list[str] = []
    for piece in re.split(r"[\s,]+", raw or ""):
        tag = _NON_WORD.sub("", piece.strip().lstrip("#"))
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            tags.append(tag)
    return tags


def read_part(raw: str) -> tuple[str, dict[str, Any], list[str]]:
    """One part as (words, settings, problems): the directive lines at its top are read and
    taken out. ``settings`` has ``images`` (0-based positions in the post's photos),
    ``hashtags`` and ``topic`` where given."""
    lines = raw.strip("\n").split("\n")
    settings: dict[str, Any] = {}
    problems: list[str] = []
    while lines and (not lines[0].strip() or DIRECTIVE.match(lines[0])):
        found = DIRECTIVE.match(lines[0])
        lines.pop(0)
        if not found:
            continue
        kind, value = found.group(1).lower(), found.group(2)
        if kind.startswith("photo"):
            for number in re.split(r"[\s,]+", value.strip()):
                if not number:
                    continue
                if number.isdigit() and int(number) >= 1:
                    settings.setdefault("images", []).append(int(number) - 1)
                else:
                    problems.append(f"@photo wants numbers like 1 or 2,3, not {number!r}.")
        elif kind == "topic":
            topic = " ".join(value.split())
            if len(topic) > MAX_TOPIC or any(c in topic for c in TOPIC_FORBIDDEN):
                problems.append(f"A Threads topic is at most {MAX_TOPIC} characters "
                                "and cannot contain #, a period or &.")
            elif topic:
                settings["topic"] = topic
        else:
            tags = parse_tags(value)
            if tags:
                settings.setdefault("hashtags", []).extend(tags)
    return "\n".join(lines).strip(), settings, problems


def _parts(text: str | None) -> list[tuple[str, dict[str, Any], list[str]]]:
    read = [read_part(raw) for raw in SPLIT.split(normalise(text))]
    return [item for item in read if item[0]]


def parts_of(text: str | None) -> list[str]:
    """The thread's parts, or [] when the text has no split in it."""
    parts = [words for words, _s, _p in _parts(text)]
    return parts if len(parts) >= 2 else []


def has_marks(text: str | None) -> bool:
    return bool(parts_of(text))


def part_settings(text: str | None) -> list[dict[str, Any]]:
    """Per part of ``parts_of``, what its directive lines set; [] when no part sets anything
    (or the text is no thread)."""
    items = _parts(text)
    if len(items) < 2:
        return []
    settings = [s for _w, s, _p in items]
    return settings if any(settings) else []


def _photo_problem(number: int, images: list[int], photo_count: int) -> str | None:
    late = [i + 1 for i in images if i >= photo_count]
    if not late:
        return None
    have = f"{photo_count} photo{'' if photo_count == 1 else 's'}"
    return f"Post {number} asks for photo {late[0]}, but the post has {have}."


def directive_problems(text: str | None, photo_count: int) -> list[str]:
    """What is wrong with the directive lines, said before anything is sent: a photo number
    the post does not have, a topic Threads would refuse."""
    problems: list[str] = []
    items = _parts(text)
    if len(items) < 2:
        return problems
    for number, (_words, settings, found) in enumerate(items, start=1):
        problems += [f"Post {number}: {p}" for p in found]
        late = _photo_problem(number, settings.get("images", []), photo_count)
        if late:
            problems.append(late)
    return problems


def plain(text: str | None) -> str:
    """The text without split marks: what a single post would say. A lone post is sent as
    typed (see the module's note)."""
    parts = parts_of(text)
    if parts:
        return "\n\n".join(parts)
    return normalise(text).strip()


def stray_directive(text: str | None) -> str | None:
    """A lone post's first line, when it is plainly a directive left behind (``@photo 2``,
    ``@tags #a #b``, a short ``@topic``) rather than words. Asked about, not dropped."""
    if parts_of(text):
        return None
    first = next((line for line in normalise(text).split("\n") if line.strip()), "")
    found = DIRECTIVE.match(first)
    if not found:
        return None
    _words, settings, problems = read_part(first)
    kind, value = found.group(1).lower(), found.group(2).split()
    if problems or not settings:
        return None
    if kind.startswith(("tag", "hashtag")) and not all(v.startswith("#") for v in value):
        return None
    if kind == "topic" and len(value) > 3:
        return None
    return first.strip()


def stray_message(text: str | None) -> str | None:
    """``stray_directive`` said to the operator, or None."""
    stray = stray_directive(text)
    if not stray:
        return None
    return (
        f"The post starts with “{stray[:60]}”, which only sets something for a post of a "
        "thread; on its own it would be sent as words. Delete the line, or reword it if it is meant as words."
    )


def with_marks(parts: list[str], meta: list[dict] | None = None) -> str:
    """Parts back as the text a box shows, each with the directive lines for what it sets
    (``meta``, aligned with ``parts``)."""
    out = []
    for index, part in enumerate(p for p in parts if p and p.strip()):
        own = meta[index] if meta and index < len(meta) and isinstance(meta[index], dict) else {}
        lines = []
        if own.get("images"):
            lines.append("@photos " + ",".join(str(i + 1) for i in own["images"]))
        if own.get("hashtags"):
            lines.append("@tags " + " ".join("#" + t for t in own["hashtags"]))
        if own.get("topic"):
            lines.append("@topic " + own["topic"])
        out.append("\n".join([*lines, part.strip()]))
    return "\n---\n".join(out)


# --- as posting stores a thread ------------------------------------------------------------


def thread_from_text(text: str | None, *, numbered: bool = False) -> dict | None:
    """Posting's ``options["thread"]`` -- ``{"parts", "numbered", "meta"?}`` -- for text with
    "---" lines, or None for a single post. Raises ValueError for what is wrong with it, said
    rather than healed: nothing is dropped unseen."""
    items = _parts(text)
    if len(items) < 2:
        return None
    if len(items) > MAX_PARTS:
        raise ValueError(f"A thread takes at most {MAX_PARTS} posts.")
    meta: list[dict] = []
    for number, (_words, settings, problems) in enumerate(items, start=1):
        if problems:
            raise ValueError(f"Post {number}: {problems[0]}")
        if "hashtags" in settings:
            settings["hashtags"] = settings["hashtags"][:MAX_TAGS]
        if "images" in settings:
            settings["images"] = list(dict.fromkeys(settings["images"]))
        meta.append(settings)
    thread: dict = {"parts": [words for words, _s, _p in items], "numbered": numbered}
    if any(meta):
        thread["meta"] = meta
    return thread


def photo_problem(thread: dict, photo_count: int) -> str | None:
    """A post of a stored thread asking for a photo the post does not have."""
    for number, own in enumerate(thread.get("meta") or [], start=1):
        late = _photo_problem(number, own.get("images", []), photo_count)
        if late:
            return late
    return None
