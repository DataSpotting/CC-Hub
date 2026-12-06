"""A post written as a thread: where it splits, and how.

The operator marks a split with a line of three dashes. Nothing else needs
storing, and the text reads naturally in the draft box. Platforms that do not
thread (Facebook, Instagram) get the parts joined into one post; the droplet
decides that per platform, as it decides how a part too long for one post is
split again.
"""

from __future__ import annotations

import re
from typing import Any

#: Three or more hyphens alone on a line -- or a dash that autocorrect made of
#: them (Word and phones turn "---" into an em dash).
SPLIT = re.compile(r"^[ \t]*(?:-{3,}|[\u2013\u2014]+)[ \t]*$", re.MULTILINE)
LINK_POSITIONS = ("first", "last")


#: A line at the top of a part that sets something for that post alone:
#: ``@photo 2`` (or ``@photos 1,3``: which of the post's photos go on it),
#: ``@tags #economy #markets``, ``@topic Economy`` (Threads). They stay out of
#: the words that are sent, so the text still reads naturally.
DIRECTIVE = re.compile(r"^[ \t]*@(photos?|tags?|hashtags?|topic)\b[ \t:]*(.*?)[ \t]*$", re.IGNORECASE)
MAX_TOPIC = 50
TOPIC_FORBIDDEN = "#.&"


def _split_raw(text: str | None) -> list[str]:
    return list(SPLIT.split(normalise(text)))


def read_part(raw: str) -> tuple[str, dict[str, Any], list[str]]:
    """One part as (words, settings, problems): the directive lines at its top
    are read and taken out. ``settings`` has ``images`` (0-based positions in
    the post's photos), ``hashtags`` and ``topic`` where given."""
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
                problems.append(f"A Threads topic is at most {MAX_TOPIC} characters and cannot contain #, a period or &.")
            elif topic:
                settings["topic"] = topic
        else:
            tags = [t.lstrip("#") for t in re.split(r"[\s,]+", value) if t.strip("#")]
            if tags:
                settings.setdefault("hashtags", []).extend(tags)
    return "\n".join(lines).strip(), settings, problems


def _parts(text: str | None) -> list[tuple[str, dict[str, Any], list[str]]]:
    read = [read_part(raw) for raw in _split_raw(text)]
    return [item for item in read if item[0]]


def parts_of(text: str | None) -> list[str]:
    """The thread's parts, or [] when the text has no split in it."""
    parts = [words for words, _s, _p in _parts(text)]
    return parts if len(parts) >= 2 else []


def part_settings(text: str | None) -> list[dict[str, Any]]:
    """Per part of ``parts_of``, what its directive lines set; [] when no part
    sets anything (or the text is no thread)."""
    items = _parts(text)
    if len(items) < 2:
        return []
    settings = [s for _w, s, _p in items]
    return settings if any(settings) else []


def directive_problems(text: str | None, photo_count: int) -> list[str]:
    """What is wrong with the directive lines, said before anything is sent: a
    photo number the post does not have, a topic Threads would refuse."""
    problems: list[str] = []
    items = _parts(text)
    if len(items) < 2:
        return problems
    for number, (_words, settings, found) in enumerate(items, start=1):
        problems += [f"Post {number}: {p}" for p in found]
        late = [i + 1 for i in settings.get("images", []) if i >= photo_count]
        if late:
            have = f"{photo_count} photo{'' if photo_count == 1 else 's'}"
            problems.append(f"Post {number} asks for photo {late[0]}, but the post has {have}.")
    return problems


def normalise(text: str | None) -> str:
    """Line breaks as \\n. A browser submits a textarea's as \\r\\n (the HTML
    rule for forms), and a "---" line then ends in a \\r that the split
    must not trip over -- it did, and no thread was ever seen."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def plain(text: str | None) -> str:
    """The text without split marks: what a single post would say.

    A lone post is sent as typed. Its first line is not read as a directive:
    "@Photos from the scene show..." is words, and dropping it unseen would
    send a post the operator did not write. ``stray_directive`` says when the
    line looks meant as one, so it is asked about before anything is sent.
    """
    parts = parts_of(text)
    if parts:
        return "\n\n".join(parts)
    return normalise(text).strip()


def stray_directive(text: str | None) -> str | None:
    """A lone post's first line, when it is plainly a directive left behind
    (``@photo 2``, ``@tags #a #b``, ``@topic Economy``) rather than words."""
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


def with_marks(parts: list[str], meta: list[dict] | None = None) -> str:
    """Parts back as the text the draft box shows, each with the directive
    lines for what it sets (``meta``, aligned with ``parts``)."""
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


def settings_of(post: Any) -> dict[str, Any]:
    raw = post.thread if isinstance(getattr(post, "thread", None), dict) else {}
    link = raw.get("link")
    return {
        "auto": bool(raw.get("auto")),
        "numbered": bool(raw.get("numbered")),
        "link": link if link in LINK_POSITIONS else "first",
    }


def from_form(form) -> dict[str, Any] | None:
    """The thread settings a draft form ticks, or None when all are default."""
    link = form.get("thread_link")
    chosen = {
        "auto": form.get("thread_auto") == "on",
        "numbered": form.get("thread_numbered") == "on",
        "link": link if link in LINK_POSITIONS else "first",
    }
    return None if chosen == {"auto": False, "numbered": False, "link": "first"} else chosen


#: Where a link goes in the text, as the droplet reads it: [link 1], [link 2]...
LINK_MARKER = re.compile(r"\[\s*link(?:\s*(\d{1,2}))?\s*\]", re.IGNORECASE)


def marker_problems(text: str | None, link_count: int, platforms, photo_count: int = 0) -> list[str]:
    """What the droplet would refuse about this post's markers, said before
    it is sent: a marker with no link behind it, or one in the first post of a
    thread going to Threads (its link posts are ranked down)."""
    problems = []
    numbers = [int(m.group(1) or 1) for m in LINK_MARKER.finditer(normalise(text))]
    missing = sorted({n for n in numbers if not 1 <= n <= link_count})
    if missing:
        problems.append(
            "The text has " + ", ".join(f"[link {n}]" for n in missing)
            + f" but the post has {link_count} link{'' if link_count == 1 else 's'}."
        )
    parts = parts_of(text)
    problems += directive_problems(text, photo_count)
    stray = stray_directive(text)
    if stray:
        problems.append(f"The post starts with \u201c{stray[:60]}\u201d, which only sets something "
                        "for a post of a thread; on its own it would be sent as words. Delete the line, "
                        "or reword it if it is meant as words.")
    if "threads" in (platforms or {}) and parts and LINK_MARKER.search(parts[0]):
        problems.append("Threads can't take a link in the first post of a thread: "
                        "move the [link] marker to a later post, or untick Threads.")
    return problems
