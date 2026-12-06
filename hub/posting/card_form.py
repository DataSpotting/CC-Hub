"""Reading the card style controls (templates/_card_style.html) off a form.

Compose and Automation submit the same fields, so there is one reader. Every
value goes on to ``image_service.normalise_card_style`` -- the only place a
style is validated -- in strict mode, so bad input is a message on the form.
"""

from __future__ import annotations

from hub.posting.services import image_service

#: Style key -> form field.
_FIELDS = {
    "layout": "card_layout",
    "position": "card_position",
    "text_cell": "card_text_cell",
    "text_width": "card_text_width",
    "darkness": "card_darkness",
    "focus_x": "card_focus_x",
    "focus_y": "card_focus_y",
    "direction": "card_direction",
    "strength": "card_strength",
    "end": "card_end",
}


def raw_style_from_form(form) -> dict:
    """The submitted style, unvalidated. Unticked boxes mean "inherit": the
    crop from the photo's own saved position, the end colour from Settings."""
    raw = {key: form.get(name) for key, name in _FIELDS.items()}
    raw["negative"] = form.get("card_negative") == "on"
    if form.get("card_adjust_crop") != "on":
        raw["focus_x"] = raw["focus_y"] = None
    if form.get("card_own_end") != "on":
        raw["end"] = None
    return raw


def style_from_form(form, *, default_layout: str = image_service.DEFAULT_QUOTE_LAYOUT) -> dict:
    """The submitted style, validated. Raises ValueError with a message for
    the form."""
    return image_service.normalise_card_style(
        raw_style_from_form(form), strict=True, default_layout=default_layout
    )
