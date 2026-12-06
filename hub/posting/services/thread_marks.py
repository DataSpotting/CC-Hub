"""A thread written in the message box: "---" lines between the posts.

The curator's draft box works this way, and Compose and the edit page now read
the same marks, so a thread can be typed or pasted as one piece of text. The
"Make it a thread" boxes still work and produce the same ``options["thread"]``.

A line of three or more hyphens alone (or an em/en dash, which autocorrect
makes of them) ends a post. A line at the top of a post may set something for
that post alone: ``@photo 2`` / ``@photos 1,3`` (numbers of the attached
photos), ``@tags #a #b``, ``@topic Economy`` (Threads). They are not words and
are never sent.
"""

from __future__ import annotations

import re
from typing import Any

from hub.posting.services import content_builder
from hub.posting.services.settings_service import parse_hashtag_list

SPLIT = re.compile(r"^[ \t]*(?:-{3,}|[\u2013\u2014]+)[ \t]*$", re.MULTILINE)
DIRECTIVE = re.compile(r"^[ \t]*@(photos?|tags?|hashtags?|topic)\b[ \t:]*(.*?)[ \t]*$", re.IGNORECASE)
MAX_PARTS = 25
MAX_TAGS = 15


def normalise(text: str | None) -> str:
    """A browser submits a textarea's breaks as \\r\\n; a "---" line would then
    end in a \\r and never match."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _read_part(raw: str) -> tuple[str, dict[str, Any], list[str]]:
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
            if len(topic) > content_builder.MAX_PART_TOPIC or any(c in topic for c in content_builder.TOPIC_FORBIDDEN):
                problems.append(
                    f"A Threads topic is at most {content_builder.MAX_PART_TOPIC} characters "
                    "and cannot contain #, a period or &."
                )
            elif topic:
                settings["topic"] = topic
        else:
            tags = parse_hashtag_list(value)
            if tags:
                settings.setdefault("hashtags", []).extend(tags)
    return "\n".join(lines).strip(), settings, problems


def _parts(text: str | None) -> list[tuple[str, dict[str, Any], list[str]]]:
    read = [_read_part(raw) for raw in SPLIT.split(normalise(text))]
    return [item for item in read if item[0]]


def has_marks(text: str | None) -> bool:
    return len(_parts(text)) >= 2


def thread_from_text(text: str | None, *, numbered: bool = False) -> dict | None:
    """``{"parts", "numbered", "meta"?}`` for text with "---" lines, or None for
    a single post. Raises ValueError for what is wrong with it, said rather than
    healed: nothing is dropped unseen."""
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
    """A post asking for a photo the post does not have."""
    for number, own in enumerate(thread.get("meta") or [], start=1):
        late = [i + 1 for i in own.get("images", []) if i >= photo_count]
        if late:
            have = f"{photo_count} photo{'' if photo_count == 1 else 's'}"
            return f"Post {number} asks for photo {late[0]}, but the post has {have}."
    return None


def stray_directive(text: str | None) -> str | None:
    """A lone post's first line, when it is plainly a directive left behind
    (``@photo 2``, ``@tags #a``) rather than words. Asked about, not dropped."""
    if has_marks(text):
        return None
    first = next((line for line in normalise(text).split("\n") if line.strip()), "")
    found = DIRECTIVE.match(first)
    if not found:
        return None
    _words, settings, problems = _read_part(first)
    kind, value = found.group(1).lower(), found.group(2).split()
    if problems or not settings:
        return None
    if kind.startswith(("tag", "hashtag")) and not all(v.startswith("#") for v in value):
        return None
    if kind == "topic" and len(value) > 3:
        return None
    return first.strip()


def stray_message(text: str | None) -> str | None:
    stray = stray_directive(text)
    if not stray:
        return None
    return (
        f"The post starts with “{stray[:60]}”, which only sets something for a post of a "
        "thread; on its own it would be sent as words. Delete the line, or reword it if it is meant as words."
    )
