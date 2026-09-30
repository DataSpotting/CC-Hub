"""Quote card rendering with Pillow.

A rewrite of PART E of the spec rather than a transcription of it. The original
had four faults that show up the moment real content hits it:

* ``textbbox`` was measured on wrapped text but does not account for line
  spacing, so the backing box was the wrong height for anything over one line.
* The box height used a magic ``+ 100``, which overflows for long quotes.
* ``resize`` to a fixed 1200x800 stretches any photo that is not 3:2.
* Text was wrapped at a fixed 40 characters and the font size never changed,
  so a long quote simply ran off the canvas.

The card is one continuous horizontal gradient (a blue duotone tint, matching
the operator's own site) with the author's photo -- cover-cropped to fill
its box, feathered at the edges so it dissolves into the gradient rather
than ending in a hard rectangle -- sitting on the left of it and the quote
in white on the right. Text wraps on measured width and shrinks until the
block fits.

Rendering is the most CPU-hungry thing the droplet does -- far more than the
scheduler this app deliberately keeps idle -- so cards are rendered lazily at
post time, cached by content, and produced in a worker thread so the event
loop keeps serving.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PROJECT_ROOT, settings
from app.models import Quote

logger = logging.getLogger(__name__)

#: Instagram's two native shapes. Portrait takes about a quarter more feed
#: height than square, which is why it is offered at all. Landscape is gone:
#: Instagram crops it badly and it was the only preset no platform wanted.
PRESETS: dict[str, tuple[int, int]] = {
    "square": (1080, 1080),
    "portrait": (1080, 1350),
}
DEFAULT_PRESET = "square"

#: Shipped with the app rather than taken from the host. Whether a card is
#: legible used to depend on which fonts the machine happened to have: every
#: candidate below the vendored ones is a Linux or macOS path, so on Windows
#: the lookup failed, Pillow's built-in face was used at its default size 10,
#: and a 1080px card came out with 10px text and a tofu box where the em-dash
#: should be. See static/fonts/LICENSE-DejaVu.txt.
FONTS_DIR = PROJECT_ROOT / "static" / "fonts"

FONT_CANDIDATES_BOLD = (
    str(FONTS_DIR / "DejaVuSerif-Bold.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Georgia Bold.ttf",
    "C:/Windows/Fonts/georgiab.ttf",
)

FONT_CANDIDATES_REGULAR = (
    str(FONTS_DIR / "DejaVuSerif.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
    "/System/Library/Fonts/Supplemental/Georgia.ttf",
    "C:/Windows/Fonts/georgia.ttf",
)

#: Duotone the photo (and the backdrop gradient) are mapped through, instead
#: of a neutral grey -- matches the operator's own site palette (a blue/
#: purple "galaxy" theme), sampled from a reference image they supplied.
PHOTO_TINT_SHADOW = (10, 8, 30)
PHOTO_TINT_HIGHLIGHT = (150, 185, 235)
#: Where the backdrop gradient ends, away from the photo -- darker than the
#: highlight so the white text has real contrast to sit on.
GRADIENT_END_COLOR = (5, 7, 18)

#: The photo's box is the left half of the canvas, cover-cropped to fill it
#: exactly -- the magazine-style look the operator asked to match, closer to
#: the reference images than a letterboxed, never-cropped photo was.
PHOTO_BOX_WIDTH_RATIO = 0.5
TEXT_SIDE_PADDING_RATIO = 0.05
#: How far the photo's feather extends in from each edge, as a fraction of
#: its shorter side -- how it dissolves into the gradient instead of ending
#: in a hard rectangle.
PHOTO_FEATHER_RATIO = 0.10

_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def hex_to_rgb(value: str) -> tuple[int, int, int]:
    """Parse a 6-digit hex color (``#rrggbb`` or ``rrggbb``) to an RGB tuple."""
    match = _HEX_COLOR_RE.match((value or "").strip())
    if not match:
        raise ValueError(f"{value!r} is not a 6-digit hex color")
    digits = match.group(1)
    return tuple(int(digits[i : i + 2], 16) for i in range(0, 6, 2))


def rgb_to_hex(value: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*value)


@dataclass
class CardRender:
    """What one render actually did."""

    path: Path
    #: False when the background photo could not be decoded and the card fell
    #: back to a plain one. The caller cannot infer this from author_image_id:
    #: that only says a photo was *selected*.
    background_used: bool
    #: False when the text did not fit even at the smallest font size. The
    #: card is still drawn; callers that show a preview report it.
    fits: bool = True


@dataclass
class RenderedCard:
    path: Path
    author_image_id: int | None
    cached: bool = False
    #: Whether the selected photo actually made it onto the card.
    background_used: bool = False
    #: What it was rendered with, kept with the post so a later theme change
    #: cannot rewrite history.
    preset: str = ""
    theme: str = ""
    attribution: str | None = None

    @property
    def url(self) -> str:
        return f"/media/generated/{self.path.name}"


class ImageRenderError(Exception):
    pass


class _SourceTooLarge(Exception):
    """A background photo too big to decode on a 1 GB droplet."""


#: Ceiling on a background photo's decoded size. 40 MP is ~120 MB as RGB --
#: roomier than any real camera photo, and far below Pillow's own 89 MP guard,
#: which was never chosen with this droplet's memory in mind. A photo over the
#: limit falls back to a plain background rather than taking the process out.
MAX_SOURCE_PIXELS = 40_000_000


def _find_font(candidates: tuple[str, ...]) -> str | None:
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


def _font_at(font_path: str | None, size: int) -> ImageFont.FreeTypeFont:
    """A font at an exact size, whether or not a font file was found.

    The size argument is the point of this. ``load_default()`` called with no
    argument returns a face at size 10; used from a fit loop it silently
    rendered body text at 10px on a 1080px canvas. Pillow's built-in face does
    scale when asked, so ask.
    """
    if font_path:
        return ImageFont.truetype(font_path, size=size)
    return ImageFont.load_default(size=size)


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont:
    path = _find_font(candidates)
    if path is None:
        # The first candidate is vendored, so reaching here means a broken
        # checkout rather than an unusual host -- worth an error, not a shrug.
        logger.error(
            "No usable font found; expected one at %s. Falling back to "
            "Pillow's built-in face, which has no em-dash and no accented "
            "letters.",
            FONTS_DIR,
        )
    return _font_at(path, size)


def _cover_crop(image: Image.Image, width: int, height: int) -> Image.Image:
    """Scale and centre-crop to exactly fill the box, preserving aspect.

    The spec resized straight to a fixed target, which distorts any photo
    whose aspect ratio differs -- faces end up stretched.

    Crops first, then resizes, which is the same pixels as the other order but
    never builds an oversized intermediate. Scaling up to cover and cropping
    afterwards would multiply the overflowing side by the ratio mismatch: a
    10000x1 PNG -- 114 bytes, and accepted by every upload check -- asked for
    a 12,000,000 x 1200 intermediate that way, 43 GB, the OOM killer taking
    uvicorn and the in-process scheduler with it. Cropping down from the
    source's own resolution first avoids that regardless of how lopsided it
    is; the box's edges are what the feather in render_card_sync then hides,
    so a badly-fitted crop is a soft fade instead of a hard, awkward line.
    """
    target_ratio = width / height
    source_ratio = image.width / image.height

    # The largest centred box in the source that already has the target shape.
    if source_ratio > target_ratio:
        crop_width = max(1, round(image.height * target_ratio))
        crop_height = image.height
    else:
        crop_width = image.width
        crop_height = max(1, round(image.width / target_ratio))

    left = (image.width - crop_width) // 2
    top = (image.height - crop_height) // 2
    cropped = image.crop((left, top, left + crop_width, top + crop_height))

    return cropped.resize((width, height), Image.Resampling.LANCZOS)


#: Longest side of the copy an image post is sent from. Every platform
#: recompresses or caps anything bigger, and Instagram/Threads fetch this file
#: over the network, so there is nothing to gain from a 6000px original.
POST_IMAGE_MAX_SIDE = 2048
POST_IMAGE_QUALITY = 90
#: Instagram rejects a feed image outside 4:5 (portrait) to 1.91:1 (landscape).
INSTAGRAM_MIN_RATIO = 4 / 5
INSTAGRAM_MAX_RATIO = 1.91


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """RGB with transparency laid over white, which is what a JPEG can hold."""
    if image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return image.convert("RGB")


def make_public_jpeg(source: Path, destination: Path) -> Path:
    """Write the JPEG an image post is actually sent from.

    Instagram only takes JPEG and Threads/Instagram fetch by URL, so one
    normalised copy under ``generated/`` (the only public folder) serves every
    platform. Phone photos are rotated by an EXIF flag rather than in their
    pixels; that is applied here, or they would post sideways.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as opened:
        # For a JPEG this makes the decoder scale down while reading, so a
        # very large photo is never held at full size.
        opened.draft("RGB", (POST_IMAGE_MAX_SIDE, POST_IMAGE_MAX_SIDE))
        image = ImageOps.exif_transpose(opened)
        image = _flatten_to_rgb(image)
        image.thumbnail(
            (POST_IMAGE_MAX_SIDE, POST_IMAGE_MAX_SIDE), Image.Resampling.LANCZOS
        )
        # Written beside the destination and renamed, so a fetch that lands
        # mid-write never sees half a file.
        partial = destination.with_suffix(".part")
        image.save(partial, "JPEG", quality=POST_IMAGE_QUALITY, optimize=True)
    partial.replace(destination)
    return destination


def crop_to_ratio(
    source: Path,
    destination: Path,
    *,
    min_ratio: float = INSTAGRAM_MIN_RATIO,
    max_ratio: float = INSTAGRAM_MAX_RATIO,
) -> Path:
    """Centre-crop to the nearest allowed aspect ratio, if it is outside it.

    Returns ``source`` untouched when it already fits, so nothing is written
    for the common case. Crops from the source's own pixels and never scales,
    for the same reason ``_cover_crop`` does.
    """
    with Image.open(source) as image:
        width, height = image.size
        ratio = width / height
        if min_ratio <= ratio <= max_ratio:
            return source

        if ratio > max_ratio:
            crop_width, crop_height = max(1, round(height * max_ratio)), height
        else:
            crop_width, crop_height = width, max(1, round(width / min_ratio))

        left = (width - crop_width) // 2
        top = (height - crop_height) // 2
        cropped = image.crop((left, top, left + crop_width, top + crop_height))
        cropped.convert("RGB").save(
            destination, "JPEG", quality=POST_IMAGE_QUALITY, optimize=True
        )
    return destination


#: Licences that oblige the card to name the photographer: CC BY and CC BY-SA.
#: Public domain and CC0 ask for nothing, and neither does a photo the
#: operator uploaded (no licence is stored for it).
_ATTRIBUTION_LICENCE = re.compile(r"^\s*CC[ -]BY\b", re.IGNORECASE)
#: Commons' "Artist" field can be a whole paragraph; a credit line is a name.
CREDIT_MAX_CHARS = 40


def needs_attribution(licence: str | None) -> bool:
    return bool(licence and _ATTRIBUTION_LICENCE.match(licence))


def attribution_line(credit: str | None, licence: str | None) -> str | None:
    """The small credit printed on a card, or None when none is owed."""
    if not needs_attribution(licence):
        return None
    name = " ".join((credit or "").split())
    if len(name) > CREDIT_MAX_CHARS:
        name = name[: CREDIT_MAX_CHARS - 1].rstrip() + "\u2026"
    return f"Photo: {name}, {licence.strip()}" if name else f"Photo: {licence.strip()}"


def _ellipsise(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_width: int
) -> str:
    """Shorten to fit, keeping the licence end which is the part that matters."""
    if draw.textlength(text, font=font) <= max_width:
        return text
    while len(text) > 1 and draw.textlength(text + "\u2026", font=font) > max_width:
        text = text[:-1]
    return text.rstrip() + "\u2026"


def _feathered_mask(size: tuple[int, int], feather: int) -> Image.Image:
    """An 'L' mask, opaque in the middle and fading to transparent over
    ``feather`` pixels at every edge -- how the photo dissolves into the
    gradient instead of ending in a hard rectangle.
    """
    width, height = size
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rectangle(
        [feather, feather, width - 1 - feather, height - 1 - feather], fill=255
    )
    return mask.filter(ImageFilter.GaussianBlur(radius=max(1, feather / 2)))


def _gradient(
    width: int, height: int, start: tuple[int, int, int], end: tuple[int, int, int]
) -> Image.Image:
    """A horizontal gradient the full size of the card -- the backdrop
    everything else is composited onto.

    Built as the whole canvas rather than only behind the text: the photo is
    never cropped to fill its box, so whatever space it leaves empty needs to
    show the same continuous image, not a seam against a flat fill.
    """
    row = Image.new("RGB", (width, 1))
    for x in range(width):
        t = x / max(1, width - 1)
        row.putpixel(
            (x, 0), tuple(round(start[i] + (end[i] - start[i]) * t) for i in range(3))
        )
    return row.resize((width, height))


def _wrap_to_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
) -> list[str]:
    """Greedy wrap on measured pixel width rather than a character count."""
    lines: list[str] = []

    for paragraph in text.split("\n"):
        words = paragraph.split()
        if not words:
            lines.append("")
            continue

        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if draw.textlength(candidate, font=font) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)

    return lines


def _fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_path: str | None,
    max_width: int,
    max_height: int,
    *,
    start_size: int,
    min_size: int = 20,
) -> tuple[ImageFont.FreeTypeFont, list[str], int]:
    """Largest font size at which the wrapped text fits the box."""
    size = start_size

    while size >= min_size:
        font = _font_at(font_path, size)
        lines = _wrap_to_width(draw, text, font, max_width)
        line_height = int(size * 1.35)
        total = line_height * len(lines)

        if total <= max_height:
            return font, lines, line_height

        size -= 2

    font = _font_at(font_path, min_size)
    lines = _wrap_to_width(draw, text, font, max_width)
    return font, lines, int(min_size * 1.35)


def _lines_fit(
    draw: ImageDraw.ImageDraw,
    font: ImageFont.FreeTypeFont,
    lines: list[str],
    line_height: int,
    max_width: int,
    max_height: int,
) -> bool:
    """Whether wrapped text really sits inside its box.

    ``_fit_text`` shrinks the font until the *height* fits, but a single word
    wider than the box cannot be wrapped, so it can still spill sideways.
    """
    widest = max((draw.textlength(line, font=font) for line in lines), default=0)
    return line_height * len(lines) <= max(1, max_height) and widest <= max_width + 1


def normalise_preset(preset: str | None) -> str:
    """The name of a real preset, whatever was asked for.

    Every caller takes this from a form field, and the name reaches the cache
    filename as well as the canvas size. Left raw, ``preset="../../x"`` walked
    the rendered card out of MEDIA_ROOT -- creating directories on the way,
    because render writes with ``parents=True`` -- and came back in the JSON
    ``url``, which the Quotes page drops into an ``src="..."`` attribute.
    """
    return preset if preset in PRESETS else DEFAULT_PRESET


def _cache_key(
    quote_id: int,
    author_image_id: int | None,
    preset: str,
    text: str,
    theme_key: str = "",
    photo_credit: str = "",
) -> str:
    # Only folded in when there is one, so every card without a credit keeps
    # the key -- and the cached file -- it already had.
    credit_part = f"|{photo_credit}" if photo_credit else ""
    digest = hashlib.sha256(
        f"{quote_id}|{author_image_id}|{preset}|{text}|{theme_key}{credit_part}".encode()
    ).hexdigest()[:16]
    return f"quote-{quote_id}-{preset}-{digest}.jpg"


def render_card_sync(
    *,
    quote_text: str,
    author_name: str | None,
    background_path: Path | None,
    output_path: Path,
    preset: str = "square",
    tint_shadow: tuple[int, int, int] = PHOTO_TINT_SHADOW,
    tint_highlight: tuple[int, int, int] = PHOTO_TINT_HIGHLIGHT,
    photo_credit: str | None = None,
    duotone: bool = True,
    upright: bool = False,
) -> CardRender:
    """Render one card. Pure CPU work -- called in a worker thread.

    A single blue-duotone gradient fills the whole canvas. The author's
    photo -- tinted to match, scaled to fit whole inside its box on the left
    rather than cropped -- sits on top of it; the quote is drawn in white on
    the right. With no usable photo, the gradient alone is the card.
    """
    width, height = PRESETS[normalise_preset(preset)]

    source: Image.Image | None = None
    if background_path and Path(background_path).is_file():
        try:
            with Image.open(background_path) as opened:
                # Checked before convert(), which is what decodes the pixels.
                # Pillow's own bomb guard allows 89 MP -- 268 MB once it is RGB
                # -- which a 1 GB droplet running MySQL cannot spare.
                pixels = opened.width * opened.height
                if pixels > MAX_SOURCE_PIXELS:
                    raise _SourceTooLarge(
                        f"{opened.width}x{opened.height} is {pixels / 1e6:.0f} MP, "
                        f"over the {MAX_SOURCE_PIXELS / 1e6:.0f} MP limit"
                    )
                if upright:
                    # A phone photo is stored sideways with a flag saying so.
                    # Author photos never needed this; a photo the operator
                    # picked from a phone does.
                    opened = ImageOps.exif_transpose(opened)
                source = opened.convert("RGB").copy()
        except (OSError, _SourceTooLarge, Image.DecompressionBombError) as exc:
            logger.warning(
                "Could not use %s as a background (%s); falling back to the "
                "plain gradient.",
                background_path,
                exc,
            )
            source = None

    canvas = _gradient(width, height, tint_highlight, GRADIENT_END_COLOR)

    background_used = False
    photo_box_width = round(width * PHOTO_BOX_WIDTH_RATIO)
    if source is not None:
        filled = _cover_crop(source, photo_box_width, height)
        if duotone:
            tinted = ImageOps.colorize(
                filled.convert("L"), black=tint_shadow, white=tint_highlight
            ).convert("RGBA")
        else:
            tinted = filled.convert("RGBA")
        feather = round(min(tinted.size) * PHOTO_FEATHER_RATIO)
        tinted.putalpha(_feathered_mask(tinted.size, feather))
        canvas.paste(tinted, (0, 0), tinted)
        background_used = True

    draw = ImageDraw.Draw(canvas)

    text_left = photo_box_width
    text_width = width - text_left
    side_padding = round(width * TEXT_SIDE_PADDING_RATIO)
    text_max_width = text_width - 2 * side_padding

    quote_font_path = _find_font(FONT_CANDIDATES_BOLD)
    author_font = _load_font(FONT_CANDIDATES_REGULAR, max(20, int(text_width * 0.06)))

    body = quote_text.strip().strip('"“”')
    attribution = f"— {author_name}" if author_name else ""
    attribution_gap = int(height * 0.07)
    attribution_height = (
        draw.textbbox((0, 0), attribution, font=author_font)[3] if attribution else 0
    )

    # Decorative opening quotation mark, centred above the text.
    mark_size = int(text_width * 0.16)
    mark_offset = int(mark_size * 0.95)

    text_height_budget = (
        height
        - mark_offset
        - (attribution_gap + attribution_height if attribution else 0)
        - int(height * 0.1)
    )

    font, lines, line_height = _fit_text(
        draw,
        body,
        quote_font_path,
        text_max_width,
        max(1, text_height_budget),
        start_size=int(width * 0.042),
        min_size=max(14, int(text_width * 0.03)),
    )

    text_block_height = line_height * len(lines)
    composition_height = mark_offset + text_block_height + (
        attribution_gap + attribution_height if attribution else 0
    )
    composition_top = max(0, (height - composition_height) // 2)

    mark_font = _load_font(FONT_CANDIDATES_BOLD, mark_size)
    mark_width = draw.textlength("“", font=mark_font)
    draw.text(
        (text_left + (text_width - mark_width) / 2, composition_top),
        "“",
        font=mark_font,
        fill=(232, 229, 238),
    )

    y = composition_top + mark_offset
    for line in lines:
        line_width = draw.textlength(line, font=font)
        x = text_left + (text_width - line_width) / 2
        draw.text((x, y), line, font=font, fill=(255, 255, 255))
        y += line_height

    if attribution:
        y += attribution_gap
        attribution_width = draw.textlength(attribution, font=author_font)
        x = text_left + (text_width - attribution_width) / 2
        draw.text((x, y), attribution, font=author_font, fill=(225, 223, 232))

    # Last, so nothing covers it. Only when the photo actually made it onto
    # the card: a credit under a plain gradient would name a photo nobody sees.
    if photo_credit and background_used:
        credit_font = _load_font(FONT_CANDIDATES_REGULAR, max(12, round(width * 0.019)))
        margin = round(width * 0.025)
        line = _ellipsise(draw, photo_credit, credit_font, photo_box_width - 2 * margin)
        bottom = draw.textbbox((0, 0), line, font=credit_font)[3]
        position = (margin, height - margin - bottom)
        # A 1px shadow keeps it readable over both the light and dark parts of
        # the feathered photo.
        draw.text((position[0] + 1, position[1] + 1), line, font=credit_font, fill=(0, 0, 0))
        draw.text(position, line, font=credit_font, fill=(240, 238, 246))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, "JPEG", quality=92)
    return CardRender(
        path=output_path,
        background_used=background_used,
        fits=_lines_fit(
            draw, font, lines, line_height, text_max_width, text_height_budget
        ),
    )


# --- A card from the operator's own image -----------------------------------

CARD_LAYOUTS = ("overlay", "split")
CARD_POSITIONS = ("top", "center", "bottom")
DEFAULT_CARD_LAYOUT = "overlay"
DEFAULT_CARD_POSITION = "center"
MAX_CARD_TEXT = 600
MAX_CARD_ATTRIBUTION = 120
#: Off / light / medium / strong. A photo can be anything -- pale sky, busy
#: crowd -- so the operator chooses how much to darken it under the words.
CARD_DARKNESS_ALPHA = (0.0, 0.25, 0.45, 0.65)
DEFAULT_CARD_DARKNESS = 2


def normalise_card_options(raw: dict | None, *, strict: bool = False) -> dict:
    """The one reader of a custom card's options.

    The values reach a renderer and, via ``shape``, a canvas size, so they are
    whitelisted and clamped here and nowhere else (same rule as
    ``normalise_preset``). ``strict`` is for input a person just submitted: a
    bad colour or an empty quote raises ValueError with a message for the form.
    Without it -- options already stored -- odd values heal to defaults, so an
    old row can never crash a send.
    """
    raw = raw or {}

    # Line breaks are kept: a quote typed as verse should stay verse.
    text = str(raw.get("text") or "").replace("\r", "").strip()
    if strict:
        if not text:
            raise ValueError("Type the quote to put on the image.")
        if len(text) > MAX_CARD_TEXT:
            raise ValueError(f"The quote is over {MAX_CARD_TEXT} characters.")
    text = text[:MAX_CARD_TEXT]

    attribution = " ".join(str(raw.get("attribution") or "").split())
    if strict and len(attribution) > MAX_CARD_ATTRIBUTION:
        raise ValueError(f"The attribution is over {MAX_CARD_ATTRIBUTION} characters.")
    attribution = attribution[:MAX_CARD_ATTRIBUTION]

    layout = raw.get("layout")
    if strict and layout not in CARD_LAYOUTS:
        raise ValueError("Choose a layout.")
    layout = layout if layout in CARD_LAYOUTS else DEFAULT_CARD_LAYOUT

    position = raw.get("position")
    position = position if position in CARD_POSITIONS else DEFAULT_CARD_POSITION

    try:
        darkness = int(raw.get("darkness", DEFAULT_CARD_DARKNESS))
    except (TypeError, ValueError):
        darkness = DEFAULT_CARD_DARKNESS
    darkness = min(max(darkness, 0), len(CARD_DARKNESS_ALPHA) - 1)

    colours = {}
    for key, default in (("shadow", PHOTO_TINT_SHADOW), ("highlight", PHOTO_TINT_HIGHLIGHT)):
        try:
            colours[key] = rgb_to_hex(hex_to_rgb(str(raw.get(key) or "")))
        except ValueError:
            if strict and raw.get(key):
                raise ValueError(f"{raw.get(key)!r} is not a colour like #1a2b3c.") from None
            colours[key] = rgb_to_hex(default)

    return {
        "text": text,
        "attribution": attribution,
        "layout": layout,
        "shape": normalise_preset(raw.get("shape")),
        "duotone": _truthy(raw.get("duotone")),
        "shadow": colours["shadow"],
        "highlight": colours["highlight"],
        "darkness": darkness,
        "position": position,
        "add_hashtags": _truthy(raw.get("add_hashtags")),
    }


def _truthy(value: object) -> bool:
    return value is True or str(value).lower() in ("1", "true", "on", "yes")


def _open_upright(path: Path) -> Image.Image:
    """The photo as a card should see it: rotated as its EXIF says, RGB, and
    refused rather than substituted if it cannot be read."""
    try:
        with Image.open(path) as opened:
            pixels = opened.width * opened.height
            if pixels > MAX_SOURCE_PIXELS:
                raise ImageRenderError(
                    f"The photo is {pixels / 1e6:.0f} megapixels, over the "
                    f"{MAX_SOURCE_PIXELS / 1e6:.0f} MP limit."
                )
            return ImageOps.exif_transpose(opened).convert("RGB").copy()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ImageRenderError(f"The photo could not be read: {exc}") from exc


def _draw_shadowed(
    canvas: Image.Image,
    position: tuple[float, float],
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int],
) -> None:
    """Text with a soft dark halo, so it reads over a light patch of a photo."""
    halo = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(halo).text(
        (position[0] + 2, position[1] + 3), text, font=font, fill=(0, 0, 0, 200)
    )
    halo = halo.filter(ImageFilter.GaussianBlur(radius=max(3, canvas.width // 180)))
    canvas.alpha_composite(halo)
    ImageDraw.Draw(canvas).text(position, text, font=font, fill=fill)


def _render_overlay_sync(
    source_path: Path, options: dict, output_path: Path
) -> CardRender:
    """The photo fills the card and the quote sits on top of it."""
    width, height = PRESETS[options["shape"]]
    photo = _cover_crop(_open_upright(source_path), width, height)

    if options["duotone"]:
        photo = ImageOps.colorize(
            photo.convert("L"),
            black=hex_to_rgb(options["shadow"]),
            white=hex_to_rgb(options["highlight"]),
        )
    alpha = CARD_DARKNESS_ALPHA[options["darkness"]]
    if alpha:
        photo = Image.blend(photo, Image.new("RGB", photo.size, (0, 0, 0)), alpha)

    canvas = photo.convert("RGBA")
    measure = ImageDraw.Draw(canvas)

    margin = round(width * 0.08)
    box_width = width - 2 * margin
    body = options["text"].strip().strip('"\u201c\u201d')
    attribution = f"\u2014 {options['attribution']}" if options["attribution"] else ""

    author_font = _load_font(FONT_CANDIDATES_REGULAR, max(18, int(width * 0.034)))
    author_height = measure.textbbox((0, 0), attribution, font=author_font)[3] if attribution else 0
    author_gap = int(height * 0.035) if attribution else 0
    mark_size = int(width * 0.11)

    budget = int(height * 0.82) - mark_size - author_height - author_gap
    font, lines, line_height = _fit_text(
        measure,
        body,
        _find_font(FONT_CANDIDATES_BOLD),
        box_width,
        max(1, budget),
        start_size=int(width * 0.062),
        min_size=max(16, int(width * 0.028)),
    )
    block = line_height * len(lines)
    fits = _lines_fit(measure, font, lines, line_height, box_width, budget)

    total = mark_size + block + author_gap + author_height
    top = {
        "top": margin,
        "center": (height - total) // 2,
        "bottom": height - margin - total,
    }[options["position"]]
    top = max(0, top)

    mark_font = _load_font(FONT_CANDIDATES_BOLD, mark_size)
    _draw_shadowed(
        canvas, ((width - measure.textlength("\u201c", font=mark_font)) / 2, top - mark_size * 0.15),
        "\u201c", mark_font, (235, 232, 242),
    )
    y = top + mark_size
    for line in lines:
        x = (width - measure.textlength(line, font=font)) / 2
        _draw_shadowed(canvas, (x, y), line, font, (255, 255, 255))
        y += line_height
    if attribution:
        y += author_gap
        x = (width - measure.textlength(attribution, font=author_font)) / 2
        _draw_shadowed(canvas, (x, y), attribution, author_font, (232, 230, 238))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, "JPEG", quality=92)
    return CardRender(path=output_path, background_used=True, fits=fits)


def render_custom_card_sync(source_path: Path, options: dict, output_path: Path) -> CardRender:
    """A card from the operator's own photo and a quote they typed.

    Deterministic: the same photo and options give the same bytes, which is
    what lets the preview promise "this is what will be posted". Raises
    :class:`ImageRenderError` if the photo cannot be used -- unlike a database
    card there is no plain-gradient fallback, because the photo is the point.
    """
    options = normalise_card_options(options)
    if options["layout"] == "overlay":
        return _render_overlay_sync(Path(source_path), options, output_path)

    render = render_card_sync(
        quote_text=options["text"],
        author_name=options["attribution"] or None,
        background_path=Path(source_path),
        output_path=output_path,
        preset=options["shape"],
        tint_shadow=hex_to_rgb(options["shadow"]),
        tint_highlight=hex_to_rgb(options["highlight"]),
        duotone=options["duotone"],
        upright=True,
    )
    if not render.background_used:
        output_path.unlink(missing_ok=True)
        raise ImageRenderError("The photo could not be read.")
    return render


async def render_quote_card(
    session: AsyncSession,
    *,
    quote: Quote,
    preset: str = "square",
    force: bool = False,
) -> RenderedCard:
    """Render (or reuse) the card for a quote.

    Picks the author's least-recently-used photo as the background. The photo
    is *not* marked used here -- the caller does that only once the post has
    actually gone out, so a failed send does not rotate the pool.
    """
    from services import quote_service, settings_service

    theme = await settings_service.get_card_theme(session)
    author_name = quote.author.name if quote.author else None

    background: Path | None = None
    author_image_id: int | None = None
    photo_credit: str | None = None
    if quote.author_id:
        image = await quote_service.select_author_image(session, quote.author_id)
        if image is not None:
            # The row is the rotation's turn either way. Keeping the id when
            # the file is gone does two things: the caller can tell "this
            # author's photo did not work" from "this author has no photos",
            # and the usage counters still advance, so a dead row moves to the
            # back of the queue instead of being picked every single time.
            author_image_id = image.id
            candidate = Path(image.image_path)
            if candidate.is_file():
                background = candidate
                photo_credit = attribution_line(image.credit, image.license)
            else:
                logger.warning(
                    "Author image %s is recorded but missing at %s",
                    image.id,
                    image.image_path,
                )

    settings.ensure_media_dirs()
    preset = normalise_preset(preset)
    theme_key = f"{theme.shadow_hex}|{theme.highlight_hex}"
    filename = _cache_key(
        quote.id, author_image_id, preset, quote.text, theme_key, photo_credit or ""
    )
    output_path = settings.generated_dir / filename

    # Belt and braces: the card is written with parents=True, so a filename
    # that escapes would silently create directories outside MEDIA_ROOT.
    # media.py makes the same containment check before serving a file.
    generated = settings.generated_dir.resolve()
    if not output_path.resolve().is_relative_to(generated):
        raise ImageRenderError(f"Refusing to write a card outside {generated}")

    if output_path.is_file() and not force:
        logger.debug("Reusing cached card %s", filename)
        # The cache key covers the photo, the text and the preset, so a hit was
        # rendered from the same inputs -- but whether the photo decoded that
        # time was not recorded. The only caller that reads background_used
        # (the Preview button) passes force=True, so this is never the value
        # anything acts on.
        return RenderedCard(
            path=output_path,
            author_image_id=author_image_id,
            cached=True,
            background_used=author_image_id is not None,
            preset=preset,
            theme=theme_key,
            attribution=photo_credit,
        )

    try:
        # to_thread keeps the render off the event loop: a card takes long
        # enough on one vCPU to stall other requests if run inline.
        render = await asyncio.to_thread(
            render_card_sync,
            quote_text=quote.text,
            author_name=author_name,
            background_path=background,
            output_path=output_path,
            preset=preset,
            tint_shadow=theme.shadow_rgb,
            tint_highlight=theme.highlight_rgb,
            photo_credit=photo_credit,
        )
    except Exception as exc:
        raise ImageRenderError(f"Could not render the quote card: {exc}") from exc

    if author_image_id is not None and not render.background_used:
        # The row points at a file Pillow will not open. Say which one: the
        # operator cannot tell from a card that simply has no photo on it.
        logger.warning(
            "Author image %s is in the rotation but could not be rendered; "
            "the card fell back to a plain background.",
            author_image_id,
        )

    logger.info("Rendered quote card %s", filename)
    return RenderedCard(
        path=output_path,
        author_image_id=author_image_id,
        background_used=render.background_used,
        preset=preset,
        theme=theme_key,
        attribution=photo_credit if render.background_used else None,
    )


def prune_generated(older_than_days: int = 30) -> int:
    """Delete cached cards older than N days. Returns how many went."""
    import time

    cutoff = time.time() - (older_than_days * 86400)
    removed = 0

    if not settings.generated_dir.is_dir():
        return 0

    for path in settings.generated_dir.glob("quote-*.jpg"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)

    return removed
