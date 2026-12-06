"""The curator's thread settings, over the hub's one "---" parser (``hub.core.threads``).

The operator marks a split with a line of three dashes in the draft box; the parsing -- splits,
``@photo`` / ``@tags`` / ``@topic`` lines, the stray-directive check -- is the core's, shared
with Compose and the post edit page. What is the curator's own: the thread settings a draft
ticks (auto, numbered, where the link goes) and the checks on ``[link n]`` markers made before
a post is handed to posting. Platforms that do not thread get the parts joined into one post;
posting decides that per platform, as it decides how a part too long for one post is split.
"""

from __future__ import annotations

import re
from typing import Any

from hub.core.threads import (  # noqa: F401 -- the curator's names for the core's parser
    DIRECTIVE,
    MAX_TOPIC,
    SPLIT,
    TOPIC_FORBIDDEN,
    directive_problems,
    normalise,
    part_settings,
    parts_of,
    plain,
    read_part,
    stray_directive,
    stray_message,
    with_marks,
)

LINK_POSITIONS = ("first", "last")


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
    stray = stray_message(text)
    if stray:
        problems.append(stray)
    if "threads" in (platforms or {}) and parts and LINK_MARKER.search(parts[0]):
        problems.append("Threads can't take a link in the first post of a thread: "
                        "move the [link] marker to a later post, or untick Threads.")
    return problems
