"""Meme ideas for a post: a template from the catalog and its two captions, from Ollama on the PC.

The model is given the post's words and a shortlist of real template names
(Imgflip's are in order of popularity, so the shortlist is the ones people know)
and answers with a few ideas. It cannot see the pictures -- a text model chooses
by name and by what it knows of each meme -- so only well-known templates are
offered, and only ones with two text boxes, which the maker's classic top and
bottom layout fits. Every idea is checked here: a template that is not in the
catalog is dropped, never "the nearest one". The operator picks, edits and adds;
nothing is posted from here.
"""

from __future__ import annotations

from hub.posting.services import meme_catalog, ollama

SHORTLIST = 120
MAX_IDEAS = 3
MAX_CAPTION = 120
SCHEMA = {
    "type": "object",
    "properties": {
        "ideas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "template": {"type": "string"},
                    "top": {"type": "string"},
                    "bottom": {"type": "string"},
                },
                "required": ["template", "top", "bottom"],
            },
        }
    },
    "required": ["ideas"],
}


def shortlist(templates: list[meme_catalog.Template]) -> list[meme_catalog.Template]:
    """Two-box templates, Imgflip's (most popular first) before Memegen's, one per name."""
    picked: dict[str, meme_catalog.Template] = {}
    for source in ("imgflip", "memegen"):
        for template in templates:
            if template.source == source and template.boxes <= 2:
                picked.setdefault(template.name.strip().lower(), template)
    return list(picked.values())[:SHORTLIST]


def _messages(text: str, names: list[str]) -> list[dict[str, str]]:
    rules = (
        "You suggest memes for a social media post. Pick templates ONLY from the list, using the name exactly "
        "as written, and write the top and bottom caption for each. Keep captions short and punchy (under "
        f"{MAX_CAPTION} characters). Base the joke on the post: do not invent facts, and never put words in a "
        "real person's mouth or make claims about someone that the post does not make. "
        f"Give {MAX_IDEAS} ideas using different templates. Reply as JSON: "
        '{"ideas": [{"template": "...", "top": "...", "bottom": "..."}]}.'
    )
    return [
        {"role": "system", "content": rules},
        {"role": "user", "content": "Templates:\n" + "\n".join(names) + f"\n\nThe post:\n{text}"},
    ]


def checked(reply: dict, by_name: dict[str, meme_catalog.Template]) -> list[dict]:
    """The usable ideas in a reply: a known template and at least one caption."""
    ideas, used = [], set()
    for raw in reply.get("ideas") or []:
        if not isinstance(raw, dict):
            continue
        template = by_name.get(str(raw.get("template") or "").strip().lower())
        top = " ".join(str(raw.get("top") or "").split())[:MAX_CAPTION]
        bottom = " ".join(str(raw.get("bottom") or "").split())[:MAX_CAPTION]
        if template is None or template.key in used or not (top or bottom):
            continue
        used.add(template.key)
        ideas.append({"template": template.public(), "top": top, "bottom": bottom})
    return ideas[:MAX_IDEAS]


async def suggest(text: str, *, model: str | None = None, transport=None) -> tuple[list[dict], str]:
    """(ideas, the model that made them). Raises OllamaUnavailable or ValueError, said plainly."""
    text = " ".join((text or "").split())[:1000]
    if not text:
        raise ValueError("Write what the post says first: the ideas start from it.")
    cache = await meme_catalog.catalog()
    candidates = shortlist(list(cache.templates.values()))
    if not candidates:
        raise ValueError("The meme templates could not be loaded, so there is nothing to choose from. Try again.")
    by_name = {t.name.strip().lower(): t for t in candidates}
    chosen = await ollama.pick_model(model, transport)
    messages = _messages(text, [t.name for t in candidates])
    reply = await ollama.chat_json(chosen, messages, SCHEMA, transport)
    ideas = checked(reply, by_name)
    if not ideas:
        # One more try, saying what was wrong: usually a template not on the list.
        messages += [
            {"role": "assistant", "content": str(reply)},
            {"role": "user", "content": "None of those used a template name exactly as listed. Try again."},
        ]
        ideas = checked(await ollama.chat_json(chosen, messages, SCHEMA, transport), by_name)
    if not ideas:
        raise ValueError(f"{chosen} did not pick templates from the list. Ask again, or try another model.")
    return ideas, chosen
