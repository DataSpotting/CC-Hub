"""The two versions of a post that Compose's **Make A/B test** schedules.

The operator writes the post as it should go out with the thing being tested --
the photo, the link, the hashtags, the thread, the new wording -- and this makes
the version without it. That version is A and the composed one is B, so across
every test "B" is the version *with* the change and a pooled "B won" reads as
"the change won". Only one thing differs, or a result could not be put down to it.

Pure: it builds the two posts' text and options and says what each is; the route
copies photos, schedules, and files them into a test.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass

from hub.posting.services.ab_tests import TestError
from hub.posting.services.platforms import registry
from hub.posting.services.posting_service import LINK_MARKER, link_placement_for

#: What the button can change, in the order the form offers them.
BUTTON_KINDS = ("photo", "meme", "link", "link_placement", "hashtags", "thread", "wording")
DEFAULT_GAP_HOURS = 4
MAX_GAP_HOURS = 48


@dataclass
class Version:
    custom_text: str | None
    options: dict
    platform_options: dict
    description: str


def _without_photos(options: dict) -> dict:
    out = {k: v for k, v in options.items() if k not in ("image_paths", "image_alt")}
    thread = out.get("thread")
    if thread and thread.get("meta"):
        thread = dict(thread)
        thread["meta"] = [{k: v for k, v in m.items() if k != "photos"} for m in thread["meta"]]
        if not any(thread["meta"]):
            thread.pop("meta")
        out["thread"] = thread
    return out


def _strip_markers(text: str | None) -> str:
    return re.sub(r"[ \t]+\n", "\n", LINK_MARKER.sub("", text or "")).strip()


def _too_long(platform: str, text: str) -> str | None:
    cls = registry.ADAPTERS.get(platform)
    adapter = cls({}) if cls else None
    limit = getattr(adapter, "max_text_length", None)
    if adapter is None or not limit:
        return None
    if adapter.text_length(text) > limit:
        return f"As one post it is too long for {cls.display_name} ({limit} characters)."
    return None


def make_pair(
    kind: str,
    platform: str,
    *,
    custom_text: str | None,
    options: dict,
    platform_options: dict,
    b_text: str | None = None,
) -> tuple[Version, Version]:
    """(A, B): A without the thing, B as composed. Raises TestError, said plainly."""
    if kind not in BUTTON_KINDS:
        raise TestError("Pick what the test changes.")
    options = copy.deepcopy(options or {})
    platform_options = copy.deepcopy(platform_options or {})
    b = Version(custom_text, options, platform_options, "")
    a = Version(custom_text, copy.deepcopy(options), copy.deepcopy(platform_options), "")

    if kind in ("photo", "meme"):
        if not options.get("image_paths"):
            thing = "a meme" if kind == "meme" else "a photo"
            raise TestError(f"Attach {thing} first: B is the version with it, A the same post without.")
        a.options = _without_photos(options)
        if not (custom_text or "").strip():
            raise TestError("Without the photo there would be nothing left to post: write some text too.")
        a.description, b.description = (
            ("no meme", "with the meme") if kind == "meme" else ("no photo", "with the photo")
        )
    elif kind == "link":
        if not options.get("links"):
            raise TestError("Add the link first: B is the version with it, A the same post without.")
        a.options.pop("links", None)
        a.options.pop("link", None)
        a.custom_text = _strip_markers(custom_text) or None
        if a.options.get("thread"):
            a.options["thread"]["parts"] = [_strip_markers(p) for p in a.options["thread"]["parts"]]
        if not a.custom_text and not a.options.get("image_paths"):
            raise TestError("Without the link there would be nothing left to post.")
        a.description, b.description = "no link", "with the link"
    elif kind == "link_placement":
        if not options.get("links"):
            raise TestError("Add the link first: this test moves it between the post and a comment or card.")
        cls = registry.ADAPTERS.get(platform)
        adapter = cls({}) if cls else None
        current = link_placement_for(adapter, platform_options)
        if current == "post":
            other = "card" if getattr(adapter, "supports_link_card", False) else (
                "comment" if getattr(adapter, "supports_link_comment", False) else None
            )
        else:
            other = "post"
        if other is None:
            raise TestError(f"{cls.display_name} only puts a link in the post, so there is nothing to compare.")
        # B is the link in the post's own text; A wherever else it can go.
        b.platform_options["link_placement"] = "post"
        a.platform_options["link_placement"] = other if current == "post" else current
        words = {"post": "in the post", "card": "in a preview card", "comment": "in the first comment"}
        a.description, b.description = f"link {words[a.platform_options['link_placement']]}", "link in the post"
    elif kind == "hashtags":
        if not options.get("hashtags"):
            raise TestError("Add the hashtags first: B is the version with them, A the same post without.")
        a.options.pop("hashtags", None)
        a.description, b.description = "no hashtags", "with hashtags"
    elif kind == "thread":
        if not options.get("thread"):
            raise TestError("Make it a thread first: B is the thread, A the same words as one post.")
        a.options.pop("thread", None)
        a.custom_text = "\n\n".join(options["thread"]["parts"])
        problem = _too_long(platform, a.custom_text)
        if problem:
            raise TestError(problem + " A thread test needs words that also fit in one.")
        a.description, b.description = "one post", "a thread"
    elif kind == "wording":
        if options.get("thread"):
            raise TestError("A wording test takes a single post, not a thread.")
        new = (b_text or "").strip()
        if not new:
            raise TestError("Write version B's wording (or have it written for you).")
        if new == (custom_text or "").strip():
            raise TestError("Version B's wording is the same as A's.")
        problem = _too_long(platform, new)
        if problem:
            raise TestError("Version B: " + problem)
        a.description, b.description = "as written", "new wording"
        b.custom_text = new
    return a, b


def test_name(kind: str, text: str | None) -> str:
    from hub.posting.services.ab_tests import CHANGE_KINDS

    words = " ".join((text or "").split()[:6])
    return f"{CHANGE_KINDS[kind]}: {words}" if words else CHANGE_KINDS[kind]
