"""Quote card rendering with Pillow.

A rewrite of PART E of the spec rather than a transcription of it. The original
had four faults that show up the moment real content hits it:

* ``textbbox`` was measured on wrapped text but does not account for line
  spacing, so the backing box was the wrong height for anything over one line.
* The box height used a magic ``+ 100``, which overflows for long quotes.
* ``resize`` to a fixed 1200x800 stretches any photo that is not 3:2.
* Text was wrapped at a fixed 40 characters and the font size never changed,
  so a long quote simply ran off the canvas.

The card is one continuous gradient (a blue duotone tint, matching the
operator's own site) with the author's photo -- cover-cropped to fill its
box, feathered at the edges so it dissolves into the gradient rather than
ending in a hard rectangle -- and the quote in white. By default the photo
is on the left and the quote on the right; a card style (see
``normalise_card_style``) can move either, lay the words over the photo on
a grid, show the whole photo uncropped, or change the gradient. Text wraps
on measured width and shrinks until the block fits.

Rendering is the most CPU-hungry thing the droplet does -- far more than the
scheduler this app deliberately keeps idle -- so cards are rendered lazily at
post time, cached by content, and produced in a worker thread so the event
loop keeps serving.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import PACKAGE_DIR, settings
from hub.posting.models import AuthorImage, Quote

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
FONTS_DIR = PACKAGE_DIR / "static" / "fonts"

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
    #: The photographer's name alone, only where the licence makes a credit
    #: owed -- what the alt text says ("by ..."), where ``attribution`` is the
    #: whole printed line ("Photo: ..., CC BY").
    credit_name: str | None = None
    #: The style it was drawn with, for the history row. Empty for the
    #: original card, so rows written before styles existed look the same.
    style: dict | None = None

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


def _cover_crop(
    image: Image.Image,
    width: int,
    height: int,
    focus: tuple[float, float] = (0.5, 0.5),
) -> Image.Image:
    """Scale and crop to exactly fill the box, preserving aspect.

    ``focus`` says where the crop window sits in the part of the photo that
    does not fit: (0.5, 0.5) is the centre, (0.5, 0.0) keeps the top and
    (0.5, 1.0) the bottom. It moves the window only -- never its size -- so a
    face that the centre crop cut through can be nudged back into frame.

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

    # int() floors, so the centre focus is exactly the old ``// 2``.
    left = int((image.width - crop_width) * focus[0])
    top = int((image.height - crop_height) * focus[1])
    cropped = image.crop((left, top, left + crop_width, top + crop_height))

    return cropped.resize((width, height), Image.Resampling.LANCZOS)


def _contain_fit(
    image: Image.Image,
    width: int,
    height: int,
    focus: tuple[float, float] = (0.5, 0.5),
) -> tuple[Image.Image, tuple[int, int]]:
    """The whole photo, scaled to fit inside the box, and where it goes.

    Nothing is cropped; the box's spare room is left to the gradient, and
    ``focus`` slides the photo along the side that has room. Resized straight
    from the source to a size bounded by the box, so there is no oversized
    intermediate whatever shape the source is.
    """
    scale = min(width / image.width, height / image.height)
    size = (
        max(1, min(width, round(image.width * scale))),
        max(1, min(height, round(image.height * scale))),
    )
    fitted = image.resize(size, Image.Resampling.LANCZOS)
    origin = (int((width - size[0]) * focus[0]), int((height - size[1]) * focus[1]))
    return fitted, origin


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


def is_animated_gif(source: Path) -> bool:
    """True for a GIF with more than one frame. A single-frame GIF is just a
    picture and is sent like any other photo."""
    try:
        with Image.open(source) as opened:
            return opened.format == "GIF" and getattr(opened, "n_frames", 1) > 1
    except (OSError, ValueError):
        return False


def make_public_gif(source: Path, destination: Path) -> Path:
    """The copy an animated GIF is sent from: the file itself, byte for byte.

    Re-encoding would drop the animation (or bloat it), and EXIF rotation does
    not apply to GIF. It is still checked to decode, so a file that is not a
    GIF in a ``.gif`` name never reaches a platform.
    """
    import shutil

    with Image.open(source) as opened:
        if opened.format != "GIF":
            raise ValueError(f"{source.name} is not a GIF")
        opened.seek(0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(".part")
    shutil.copyfile(source, partial)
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


#: Hue ranges (degrees) for the plain colour words a card's tone is named with.
_HUE_WORDS = (
    (15, "red"), (45, "orange"), (70, "yellow"), (160, "green"), (200, "teal"),
    (255, "blue"), (290, "purple"), (335, "pink"), (361, "red"),
)


def colour_tone(shadow_hex: str, highlight_hex: str) -> str:
    """The card's main colour as a plain word, for its alt text.

    "black and white" when both of the theme's colours are close to grey;
    otherwise the hue of the stronger (more saturated) one, with a dark warm
    colour called brown, as an earth tone reads.
    """
    import colorsys

    best: tuple[float, float, float] | None = None
    lights: list[float] = []
    for value in (shadow_hex, highlight_hex):
        try:
            red, green, blue = (c / 255 for c in hex_to_rgb(value))
        except ValueError:
            continue
        hue, light, sat = colorsys.rgb_to_hls(red, green, blue)
        lights.append(light)
        strength = sat * (1 - abs(2 * light - 1))
        if best is None or strength > best[0]:
            best = (strength, hue * 360, light)
    if best is None:
        return "blue"
    strength, hue, _light = best
    if strength < 0.12:
        return "black and white"
    word = next(name for limit, name in _HUE_WORDS if hue < limit)
    # Warm oranges and yellows on a dark card read as brown (an earth tone),
    # judged on the whole card, not on its brightest colour.
    if word in ("orange", "yellow") and sum(lights) / len(lights) < 0.5:
        return "brown"
    return word


def card_alt_text(
    author_name: str | None, credit: str | None, tone: str, photo_used: bool
) -> str:
    """What a quote card looks like, for screen readers -- never the quote.

    The words are already the post's text; the alt text says what the picture
    is. A photographer is named only when the licence owes one, and a photo is
    only claimed when one is actually on the card.
    """
    author = " ".join((author_name or "").split())
    by = f" by {' '.join(credit.split())}" if credit and photo_used else ""
    if author and photo_used:
        text = f"An image of {author}{by} in {tone} tones with the provided quote."
    elif author:
        text = f"A quote card for {author} in {tone} tones."
    else:
        text = f"An image with a quote on it, in {tone} tones."
    return text[:1000]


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


#: Directions the backdrop gradient can run in. ``lr`` is "from the highlight
#: colour on the left to the end colour on the right" -- the original card.
GRADIENT_DIRECTIONS = ("lr", "rl", "tb", "bt", "diag_down", "diag_up", "radial")
#: The small grid a diagonal or radial gradient is computed on before being
#: stretched to the card. Smooth once resized, and 4096 pixels of Python
#: rather than a million.
_GRADIENT_GRID = 64


def _gradient(
    width: int,
    height: int,
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    direction: str = "lr",
    strength: int = 100,
) -> Image.Image:
    """The backdrop gradient, the full size of the card -- everything else is
    composited onto it.

    ``strength`` is how far toward ``end`` it travels: 100 is all the way, 0 a
    solid ``start``. Built as the whole canvas rather than only behind the
    text, so wherever the photo leaves room shows one continuous image rather
    than a seam against a flat fill.
    """
    strength = min(max(int(strength), 0), 100)
    if strength < 100:
        end = tuple(round(start[i] + (end[i] - start[i]) * strength / 100) for i in range(3))

    if direction in ("lr", "rl", "tb", "bt"):
        horizontal = direction in ("lr", "rl")
        first, last = (start, end) if direction in ("lr", "tb") else (end, start)
        length = width if horizontal else height
        strip = Image.new("RGB", (length, 1) if horizontal else (1, length))
        for i in range(length):
            t = i / max(1, length - 1)
            strip.putpixel(
                (i, 0) if horizontal else (0, i),
                tuple(round(first[c] + (last[c] - first[c]) * t) for c in range(3)),
            )
        return strip.resize((width, height))

    n = _GRADIENT_GRID
    values = []
    for y in range(n):
        v = y / (n - 1)
        for x in range(n):
            u = x / (n - 1)
            if direction == "diag_down":
                t = (u + v) / 2
            elif direction == "diag_up":
                t = (u + 1 - v) / 2
            else:  # radial: start in the middle, end at the corners
                t = min(1.0, ((u - 0.5) ** 2 + (v - 0.5) ** 2) ** 0.5 / 0.5**0.5)
            values.append(round(255 * t))
    mask = Image.new("L", (n, n))
    mask.putdata(values)
    mask = mask.resize((width, height), Image.Resampling.BILINEAR)
    return ImageOps.colorize(mask, black=start, white=end)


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
    style_key: str = "",
) -> str:
    # Only folded in when there is one, so every card without a credit (or a
    # style of its own) keeps the key -- and the cached file -- it already had.
    credit_part = f"|{photo_credit}" if photo_credit else ""
    style_part = f"|{style_key}" if style_key else ""
    digest = hashlib.sha256(
        f"{quote_id}|{author_image_id}|{preset}|{text}|{theme_key}{credit_part}{style_part}".encode()
    ).hexdigest()[:16]
    return f"quote-{quote_id}-{preset}-{digest}.jpg"


# --- Card style ---------------------------------------------------------------
#
# Where the photo and the words go, and how the backdrop behind them looks.
# One dict, read only through ``normalise_card_style``: a database quote card,
# a card from the operator's own photo and the Automation schedule all use it,
# so a layout added here is available to every one of them at once.

#: The four ``split_*`` give the photo and the words a half each; ``overlay``
#: fills the card with the photo and puts the words on it; ``whole`` shows the
#: entire photo, uncropped, on the gradient, with the words wherever they go.
CARD_LAYOUTS = ("split_left", "split_right", "split_top", "split_bottom", "overlay", "whole")
SPLIT_LAYOUTS = CARD_LAYOUTS[:4]
#: Layouts whose words sit on the photo and are placed on the text grid.
GRID_LAYOUTS = ("overlay", "whole")
#: Stored before there were four splits. Read, never written.
_LEGACY_LAYOUTS = {"split": "split_left"}
DEFAULT_QUOTE_LAYOUT = "split_left"
DEFAULT_CARD_LAYOUT = "overlay"
CARD_POSITIONS = ("top", "center", "bottom")
DEFAULT_CARD_POSITION = "center"
#: The text grid is GRID_SIZE x GRID_SIZE; a cell is stored as "row,col".
GRID_SIZE = 5
#: Width of the text block on the grid, as a share of the card. "wide" is
#: everything inside the margins, which is what the overlay always used.
TEXT_WIDTHS = {"narrow": 0.42, "medium": 0.6, "wide": 1.0}
DEFAULT_TEXT_WIDTH = "wide"
#: Off / light / medium / strong. A photo can be anything -- pale sky, busy
#: crowd -- so the operator chooses how much to darken it under the words.
CARD_DARKNESS_ALPHA = (0.0, 0.25, 0.45, 0.65)
DEFAULT_CARD_DARKNESS = 2
#: "auto" runs the gradient from the photo's side toward the words, which is
#: what the original split card did.
_AUTO_DIRECTION = {
    "split_left": "lr",
    "split_right": "rl",
    "split_top": "tb",
    "split_bottom": "bt",
    "overlay": "lr",
    "whole": "lr",
}


def _truthy(value: object) -> bool:
    return value is True or str(value).lower() in ("1", "true", "on", "yes")


def _parse_cell(value: object) -> tuple[int, int] | None:
    """A grid cell from "row,col", or None for "let the layout decide"."""
    if value in (None, "", "auto"):
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        row, col = value
    else:
        row, col = str(value).split(",")
    row, col = int(row), int(col)
    if not (0 <= row < GRID_SIZE and 0 <= col < GRID_SIZE):
        raise ValueError(value)
    return row, col


def _parse_percent(value: object) -> int | None:
    if value is None or str(value).strip() in ("", "auto"):
        return None
    number = float(value)
    if not math.isfinite(number):
        # round(inf) raises OverflowError, which callers' ValueError misses.
        raise ValueError(f"{value!r} is not a finite number")
    return min(max(round(number), 0), 100)


def normalise_card_style(
    raw: dict | None,
    *,
    strict: bool = False,
    default_layout: str = DEFAULT_QUOTE_LAYOUT,
) -> dict:
    """The one reader of a card's style.

    Same rule as ``normalise_card_options``: whitelisted and clamped here and
    nowhere else. ``strict`` is for a form just submitted and raises
    ValueError with a message for it; without it a stored value heals to the
    default, so an old row can never crash a send.

    ``focus_*``, ``direction``, ``strength`` and ``end`` may be None, meaning
    "inherit": the photo's own saved crop position, the Settings theme.
    """
    raw = raw or {}

    def bad(message: str) -> None:
        if strict:
            raise ValueError(message)

    layout = raw.get("layout") or default_layout
    layout = _LEGACY_LAYOUTS.get(layout, layout)
    if layout not in CARD_LAYOUTS:
        bad("Choose a layout.")
        layout = default_layout

    position = raw.get("position")
    position = position if position in CARD_POSITIONS else DEFAULT_CARD_POSITION

    try:
        cell = _parse_cell(raw.get("text_cell"))
    except (TypeError, ValueError):
        bad("Choose a square on the text grid.")
        cell = None

    text_width = raw.get("text_width")
    text_width = text_width if text_width in TEXT_WIDTHS else DEFAULT_TEXT_WIDTH

    try:
        darkness = int(raw.get("darkness", DEFAULT_CARD_DARKNESS))
    except (TypeError, ValueError):
        darkness = DEFAULT_CARD_DARKNESS
    darkness = min(max(darkness, 0), len(CARD_DARKNESS_ALPHA) - 1)

    focus = {}
    for key in ("focus_x", "focus_y"):
        try:
            focus[key] = _parse_percent(raw.get(key))
        except (TypeError, ValueError):
            bad("The crop position is a number from 0 to 100.")
            focus[key] = None

    direction = raw.get("direction") or None
    if direction is not None and direction != "auto" and direction not in GRADIENT_DIRECTIONS:
        bad("Unknown gradient direction.")
        direction = None

    try:
        strength = _parse_percent(raw.get("strength"))
    except (TypeError, ValueError):
        bad("Gradient strength is a number from 0 to 100.")
        strength = None

    end = raw.get("end") or None
    if end is not None:
        try:
            end = rgb_to_hex(hex_to_rgb(str(end)))
        except ValueError:
            bad(f"{end!r} is not a colour like #1a2b3c.")
            end = None

    return {
        "layout": layout,
        "position": position,
        "text_cell": f"{cell[0]},{cell[1]}" if cell else "auto",
        "text_width": text_width,
        "darkness": darkness,
        "focus_x": focus["focus_x"],
        "focus_y": focus["focus_y"],
        "direction": direction,
        "strength": strength,
        "end": end,
        "negative": _truthy(raw.get("negative")),
    }


#: What a card looked like before styles existed. A style equal to this is
#: left out of the cache key, so every card rendered before keeps its file.
DEFAULT_CARD_STYLE = normalise_card_style(None)
#: The gradient the original card had, as the Settings theme stores it.
_ORIGINAL_GRADIENT = {"direction": "auto", "strength": 100, "end": rgb_to_hex(GRADIENT_END_COLOR)}


def _layout_boxes(
    layout: str, width: int, height: int
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """(photo box, text box) as (left, top, width, height)."""
    half_w = round(width * PHOTO_BOX_WIDTH_RATIO)
    half_h = round(height * PHOTO_BOX_WIDTH_RATIO)
    if layout == "split_left":
        return (0, 0, half_w, height), (half_w, 0, width - half_w, height)
    if layout == "split_right":
        return (width - half_w, 0, half_w, height), (0, 0, width - half_w, height)
    if layout == "split_top":
        return (0, 0, width, half_h), (0, half_h, width, height - half_h)
    if layout == "split_bottom":
        return (0, height - half_h, width, half_h), (0, 0, width, height - half_h)
    return (0, 0, width, height), (0, 0, width, height)


def _edge_feathered_mask(
    size: tuple[int, int], feather: int, edges: tuple[bool, bool, bool, bool]
) -> Image.Image:
    """Like ``_feathered_mask`` but only on the (left, top, right, bottom) edges
    asked for -- the whole photo fades where it meets the gradient, not where
    it meets the edge of the card, which would only shave the picture."""
    width, height = size
    left, top, right, bottom = (feather if edge else 0 for edge in edges)
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rectangle(
        [left, top, width - 1 - right, height - 1 - bottom], fill=255
    )
    if not any(edges):
        return mask
    # Blurring the whole mask would also soften the edges that must stay hard,
    # so each unfeathered side is painted opaque again afterwards.
    mask = mask.filter(ImageFilter.GaussianBlur(radius=max(1, feather / 2)))
    draw = ImageDraw.Draw(mask)
    band = feather * 2
    for edge, rect in zip(
        edges,
        (
            [0, top, band, height - 1 - bottom],
            [left, 0, width - 1 - right, band],
            [width - 1 - band, top, width - 1, height - 1 - bottom],
            [left, height - 1 - band, width - 1 - right, height - 1],
        ),
        strict=True,
    ):
        if not edge:
            draw.rectangle(rect, fill=255)
    return mask


def _treat_photo(
    photo: Image.Image,
    *,
    duotone: bool,
    shadow: tuple[int, int, int],
    highlight: tuple[int, int, int],
    negative: bool,
    darkness: float,
) -> Image.Image:
    """Negative, then duotone, then darkening -- in that order.

    The negative comes first so a duotone card stays in the theme's own two
    colours with light and dark swapped, rather than inverting the theme into
    its complement. It only ever touches the photo: the gradient and the words
    are drawn separately and never inverted.
    """
    if negative:
        photo = ImageOps.invert(photo.convert("RGB"))
    if duotone:
        photo = ImageOps.colorize(photo.convert("L"), black=shadow, white=highlight)
    if darkness:
        photo = Image.blend(
            photo.convert("RGB"), Image.new("RGB", photo.size, (0, 0, 0)), darkness
        )
    return photo


def _draw_split_text(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    *,
    canvas_width: int,
    body: str,
    attribution: str,
    position: str,
) -> bool:
    """The split card's words, centred in their half. Returns whether they fit.

    Sized from the box's shorter side, so a half that is wide and short (photo
    on top) gets the same proportions as one that is narrow and tall.
    """
    box_left, box_top, box_width, box_height = box
    side_padding = round(canvas_width * TEXT_SIDE_PADDING_RATIO)
    text_max_width = box_width - 2 * side_padding
    scale = min(box_width, box_height)

    quote_font_path = _find_font(FONT_CANDIDATES_BOLD)
    author_font = _load_font(FONT_CANDIDATES_REGULAR, max(20, int(scale * 0.06)))

    attribution_gap = int(box_height * 0.07)
    attribution_height = (
        draw.textbbox((0, 0), attribution, font=author_font)[3] if attribution else 0
    )

    # Decorative opening quotation mark, centred above the text.
    mark_size = int(scale * 0.16)
    mark_offset = int(mark_size * 0.95)

    text_height_budget = (
        box_height
        - mark_offset
        - (attribution_gap + attribution_height if attribution else 0)
        - int(box_height * 0.1)
    )

    font, lines, line_height = _fit_text(
        draw,
        body,
        quote_font_path,
        text_max_width,
        max(1, text_height_budget),
        start_size=int(canvas_width * 0.042),
        min_size=max(14, int(scale * 0.03)),
    )

    text_block_height = line_height * len(lines)
    composition_height = mark_offset + text_block_height + (
        attribution_gap + attribution_height if attribution else 0
    )
    margin = int(box_height * 0.05)
    offset = {
        "top": margin,
        "center": (box_height - composition_height) // 2,
        "bottom": box_height - margin - composition_height,
    }[position]
    composition_top = box_top + max(0, offset)

    mark_font = _load_font(FONT_CANDIDATES_BOLD, mark_size)
    mark_width = draw.textlength("“", font=mark_font)
    draw.text(
        (box_left + (box_width - mark_width) / 2, composition_top),
        "“",
        font=mark_font,
        fill=(232, 229, 238),
    )

    y = composition_top + mark_offset
    for line in lines:
        line_width = draw.textlength(line, font=font)
        x = box_left + (box_width - line_width) / 2
        draw.text((x, y), line, font=font, fill=(255, 255, 255))
        y += line_height

    if attribution:
        y += attribution_gap
        attribution_width = draw.textlength(attribution, font=author_font)
        x = box_left + (box_width - attribution_width) / 2
        draw.text((x, y), attribution, font=author_font, fill=(225, 223, 232))

    return _lines_fit(draw, font, lines, line_height, text_max_width, text_height_budget)


def _draw_grid_text(
    canvas: Image.Image,
    *,
    body: str,
    attribution: str,
    cell: tuple[int, int] | None,
    position: str,
    text_width: str,
) -> bool:
    """Words laid over the photo, placed on the text grid. Returns whether
    they fit.

    The cell says where the block goes: the outer rows and columns push it to
    the margin, the middle ones centre it, the ones between centre it on the
    cell. With no cell, ``position`` picks the top, middle or bottom of the
    centre column -- exactly the overlay card as it was before the grid.
    """
    width, height = canvas.size
    measure = ImageDraw.Draw(canvas)

    margin = round(width * 0.08)
    box_width = min(width - 2 * margin, round(width * TEXT_WIDTHS[text_width]))

    author_font = _load_font(FONT_CANDIDATES_REGULAR, max(18, int(width * 0.034)))
    author_height = measure.textbbox((0, 0), attribution, font=author_font)[3] if attribution else 0
    author_gap = int(height * 0.035) if attribution else 0
    mark_size = int(width * 0.11)

    budget = int(height * 0.82) - mark_size - author_height - author_gap
    # A narrow block starts smaller, or the words fill it as a tall thin
    # column that reaches from top to bottom whichever cell was picked.
    # "wide" keeps exactly the size the overlay always started at.
    start_scale = 0.55 + 0.45 * min(1.0, TEXT_WIDTHS[text_width])
    font, lines, line_height = _fit_text(
        measure,
        body,
        _find_font(FONT_CANDIDATES_BOLD),
        box_width,
        max(1, budget),
        start_size=int(width * 0.062 * start_scale),
        min_size=max(16, int(width * 0.028)),
    )
    block = line_height * len(lines)
    fits = _lines_fit(measure, font, lines, line_height, box_width, budget)
    total = mark_size + block + author_gap + author_height

    last = GRID_SIZE - 1
    middle = GRID_SIZE // 2
    if cell is None:
        cell = ({"top": 0, "center": middle, "bottom": last}[position], middle)
    row, col = cell

    if row == 0:
        top = margin
    elif row == last:
        top = height - margin - total
    elif row == middle:
        top = (height - total) // 2
    else:
        centre = (row + 0.5) * height / GRID_SIZE
        top = min(round(centre - total / 2), height - margin - total)
    top = max(0, top)

    if col == 0:
        box_left = margin
    elif col == last:
        box_left = width - margin - box_width
    elif col == middle:
        box_left = (width - box_width) / 2
    else:
        centre = (col + 0.5) * width / GRID_SIZE
        box_left = min(max(round(centre - box_width / 2), margin), width - margin - box_width)
    align = "left" if col < middle else "right" if col > middle else "center"

    def x_for(text_width_px: float) -> float:
        if align == "left":
            return box_left
        if align == "right":
            return box_left + box_width - text_width_px
        return box_left + (box_width - text_width_px) / 2

    mark_font = _load_font(FONT_CANDIDATES_BOLD, mark_size)
    _draw_shadowed(
        canvas, (x_for(measure.textlength("“", font=mark_font)), top - mark_size * 0.15),
        "“", mark_font, (235, 232, 242),
    )
    y = top + mark_size
    for line in lines:
        _draw_shadowed(canvas, (x_for(measure.textlength(line, font=font)), y), line, font, (255, 255, 255))
        y += line_height
    if attribution:
        y += author_gap
        x = x_for(measure.textlength(attribution, font=author_font))
        _draw_shadowed(canvas, (x, y), attribution, author_font, (232, 230, 238))

    return fits


def _load_background(background_path: Path | None, *, upright: bool) -> Image.Image | None:
    """The photo, decoded, or None if there is none or it cannot be used."""
    if not background_path or not Path(background_path).is_file():
        return None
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
            return opened.convert("RGB").copy()
    except (OSError, _SourceTooLarge, Image.DecompressionBombError) as exc:
        logger.warning(
            "Could not use %s as a background (%s); falling back to the "
            "plain gradient.",
            background_path,
            exc,
        )
        return None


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
    style: dict | None = None,
) -> CardRender:
    """Render one card. Pure CPU work -- called in a worker thread.

    A gradient fills the whole canvas; the photo goes on top of it in the box
    ``style["layout"]`` gives it, and the words in white where the layout puts
    them. With no usable photo, the gradient alone is the card. No style is
    the original card: photo left, words right, a horizontal gradient.
    """
    style = normalise_card_style(style)
    layout = style["layout"]
    width, height = PRESETS[normalise_preset(preset)]

    source = _load_background(background_path, upright=upright)

    direction = style["direction"]
    if direction in (None, "auto"):
        direction = _AUTO_DIRECTION[layout]
    gradient_end = hex_to_rgb(style["end"]) if style["end"] else GRADIENT_END_COLOR
    strength = 100 if style["strength"] is None else style["strength"]
    canvas = _gradient(width, height, tint_highlight, gradient_end, direction, strength)

    photo_box, text_box = _layout_boxes(layout, width, height)
    focus = (
        (50 if style["focus_x"] is None else style["focus_x"]) / 100,
        (50 if style["focus_y"] is None else style["focus_y"]) / 100,
    )
    over_photo = layout in GRID_LAYOUTS
    treatment = {
        "duotone": duotone,
        "shadow": tint_shadow,
        "highlight": tint_highlight,
        "negative": style["negative"],
        # Darkening is for words laid over the photo; a split's words have a
        # half of their own.
        "darkness": CARD_DARKNESS_ALPHA[style["darkness"]] if over_photo else 0.0,
    }

    background_used = False
    # Where the photo actually landed -- the credit goes in its corner.
    photo_rect = photo_box
    if source is not None:
        box_left, box_top, box_width, box_height = photo_box
        if layout == "whole":
            fitted, (dx, dy) = _contain_fit(source, box_width, box_height, focus)
            placed = _treat_photo(fitted, **treatment).convert("RGBA")
            feather = round(min(placed.size) * PHOTO_FEATHER_RATIO * 0.6)
            edges = (
                dx > 0,
                dy > 0,
                dx + placed.width < box_width,
                dy + placed.height < box_height,
            )
            placed.putalpha(_edge_feathered_mask(placed.size, feather, edges))
            photo_rect = (box_left + dx, box_top + dy, placed.width, placed.height)
            canvas.paste(placed, photo_rect[:2], placed)
        elif layout == "overlay":
            filled = _cover_crop(source, box_width, box_height, focus)
            canvas.paste(_treat_photo(filled, **treatment).convert("RGB"), (box_left, box_top))
        else:
            filled = _cover_crop(source, box_width, box_height, focus)
            tinted = _treat_photo(filled, **treatment).convert("RGBA")
            feather = round(min(tinted.size) * PHOTO_FEATHER_RATIO)
            tinted.putalpha(_feathered_mask(tinted.size, feather))
            canvas.paste(tinted, (box_left, box_top), tinted)
        background_used = True

    body = quote_text.strip().strip('"“”')
    attribution = f"— {author_name}" if author_name else ""

    if over_photo:
        canvas = canvas.convert("RGBA")
        fits = _draw_grid_text(
            canvas,
            body=body,
            attribution=attribution,
            cell=_parse_cell(style["text_cell"]),
            position=style["position"],
            text_width=style["text_width"],
        )
    else:
        fits = _draw_split_text(
            ImageDraw.Draw(canvas),
            text_box,
            canvas_width=width,
            body=body,
            attribution=attribution,
            position=style["position"],
        )

    # Last, so nothing covers it. Only when the photo actually made it onto
    # the card: a credit under a plain gradient would name a photo nobody sees.
    if photo_credit and background_used:
        draw = ImageDraw.Draw(canvas)
        credit_font = _load_font(FONT_CANDIDATES_REGULAR, max(12, round(width * 0.019)))
        margin = round(width * 0.025)
        rect_left, rect_top, rect_width, rect_height = photo_rect
        line = _ellipsise(draw, photo_credit, credit_font, rect_width - 2 * margin)
        bottom = draw.textbbox((0, 0), line, font=credit_font)[3]
        position = (rect_left + margin, rect_top + rect_height - margin - bottom)
        # A 1px shadow keeps it readable over both the light and dark parts of
        # the feathered photo.
        draw.text((position[0] + 1, position[1] + 1), line, font=credit_font, fill=(0, 0, 0))
        draw.text(position, line, font=credit_font, fill=(240, 238, 246))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, "JPEG", quality=92)
    return CardRender(path=output_path, background_used=background_used, fits=fits)


# --- A card from the operator's own image -----------------------------------

MAX_CARD_TEXT = 600
MAX_CARD_ATTRIBUTION = 120


def normalise_card_options(raw: dict | None, *, strict: bool = False) -> dict:
    """The one reader of a custom card's options.

    The values reach a renderer and, via ``shape``, a canvas size, so they are
    whitelisted and clamped here and nowhere else (same rule as
    ``normalise_preset``). ``strict`` is for input a person just submitted: a
    bad colour or an empty quote raises ValueError with a message for the form.
    Without it -- options already stored -- odd values heal to defaults, so an
    old row can never crash a send. The layout and backdrop keys are
    ``normalise_card_style``'s, so a custom card has every layout a database
    card has.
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

    if strict and not raw.get("layout"):
        raise ValueError("Choose a layout.")
    style = normalise_card_style(raw, strict=strict, default_layout=DEFAULT_CARD_LAYOUT)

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
        **style,
        "shape": normalise_preset(raw.get("shape")),
        "duotone": _truthy(raw.get("duotone")),
        "shadow": colours["shadow"],
        "highlight": colours["highlight"],
        "add_hashtags": _truthy(raw.get("add_hashtags")),
    }


def _check_photo(path: Path) -> None:
    """Refuse a custom card's photo up front, with a reason, rather than let
    the renderer quietly fall back to a plain gradient."""
    try:
        with Image.open(path) as opened:
            pixels = opened.width * opened.height
            if pixels > MAX_SOURCE_PIXELS:
                raise ImageRenderError(
                    f"The photo is {pixels / 1e6:.0f} megapixels, over the "
                    f"{MAX_SOURCE_PIXELS / 1e6:.0f} MP limit."
                )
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


def render_custom_card_sync(source_path: Path, options: dict, output_path: Path) -> CardRender:
    """A card from the operator's own photo and a quote they typed.

    Deterministic: the same photo and options give the same bytes, which is
    what lets the preview promise "this is what will be posted". Raises
    :class:`ImageRenderError` if the photo cannot be used -- unlike a database
    card there is no plain-gradient fallback, because the photo is the point.
    """
    options = normalise_card_options(options)
    _check_photo(Path(source_path))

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
        style=options,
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
    style: dict | None = None,
    author_image: AuthorImage | None = None,
) -> RenderedCard:
    """Render (or reuse) the card for a quote.

    Picks the author's least-recently-used photo as the background. The photo
    is *not* marked used here -- the caller does that only once the post has
    actually gone out, so a failed send does not rotate the pool.

    ``style`` is the post's layout and backdrop. Whatever it leaves unset comes
    from the Settings theme (the gradient) and from the photo itself (its
    saved crop position), so one schedule's style suits every author's photo.
    ``author_image`` draws that photo instead of the rotation's pick: for a
    preview, and for a retry, which must send the card that already went out.
    Otherwise a post takes its turn from the rotation.
    """
    from hub.posting.services import quote_service, settings_service

    theme = await settings_service.get_card_theme(session)
    author_name = quote.author.name if quote.author else None

    background: Path | None = None
    author_image_id: int | None = None
    photo_credit: str | None = None
    credit_name: str | None = None
    photo_focus: tuple[int | None, int | None] = (None, None)
    if quote.author_id or author_image is not None:
        image = author_image or await quote_service.select_author_image(
            session, quote.author_id
        )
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
                if photo_credit:
                    name = " ".join((image.credit or "").split())
                    credit_name = name[:CREDIT_MAX_CHARS].rstrip() or None
                photo_focus = (image.focus_x, image.focus_y)
            else:
                logger.warning(
                    "Author image %s is recorded but missing at %s",
                    image.id,
                    image.image_path,
                )

    settings.ensure_media_dirs()
    preset = normalise_preset(preset)
    theme_key = f"{theme.shadow_hex}|{theme.highlight_hex}"
    resolved = normalise_card_style({**theme.style_defaults(), **(style or {})})
    for key, saved in zip(("focus_x", "focus_y"), photo_focus, strict=True):
        if resolved[key] is None:
            resolved[key] = saved
    # A style that draws exactly the original card is left out of the key and
    # the history, so nothing rendered before styles existed changes.
    original = {**DEFAULT_CARD_STYLE, **_ORIGINAL_GRADIENT}
    plain = all(resolved[k] in (v, None) for k, v in original.items())
    style_key = "" if plain else json.dumps(resolved, sort_keys=True)
    filename = _cache_key(
        quote.id,
        author_image_id,
        preset,
        quote.text,
        theme_key,
        photo_credit or "",
        style_key,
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
            background_used=background is not None,
            preset=preset,
            theme=theme_key,
            attribution=photo_credit,
            credit_name=credit_name,
            style=None if plain else resolved,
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
            style=resolved,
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
        credit_name=credit_name if render.background_used else None,
        style=None if plain else resolved,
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
