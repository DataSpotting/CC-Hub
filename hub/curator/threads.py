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


def parts_of(text: str | None) -> list[str]:
    """The thread's parts, or [] when the text has no split in it."""
    parts = [p.strip() for p in SPLIT.split(normalise(text)) if p.strip()]
    return parts if len(parts) >= 2 else []


def normalise(text: str | None) -> str:
    """Line breaks as \\n. A browser submits a textarea's as \\r\\n (the HTML
    rule for forms), and a "---" line then ends in a \\r that the split
    must not trip over -- it did, and no thread was ever seen."""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def plain(text: str | None) -> str:
    """The text without split marks: what a single post would say."""
    parts = parts_of(text)
    return "\n\n".join(parts) if parts else normalise(text).strip()


def with_marks(parts: list[str]) -> str:
    """Parts back as the text the draft box shows."""
    return "\n---\n".join(p.strip() for p in parts if p and p.strip())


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


def is_thread(post: Any) -> bool:
    return bool(parts_of(post.text)) or settings_of(post)["auto"]


#: Where a link goes in the text, as the droplet reads it: [link 1], [link 2]...
LINK_MARKER = re.compile(r"\[\s*link(?:\s*(\d{1,2}))?\s*\]", re.IGNORECASE)


def marker_problems(text: str | None, link_count: int, platforms) -> list[str]:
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
    if "threads" in (platforms or {}) and parts and LINK_MARKER.search(parts[0]):
        problems.append("Threads can't take a link in the first post of a thread: "
                        "move the [link] marker to a later post, or untick Threads.")
    return problems
