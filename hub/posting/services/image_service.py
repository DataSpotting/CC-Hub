"""Quote card rendering with Pillow.

A rewrite of PART E of the spec rather than a transcription of it. The original
had four faults that show up the moment real content hits it:

* ``textbbox`` was measured on wrapped text but does not account for line
  spacing, so the backing box was the wrong height for anything over one line.
* The box height used a magic ``+ 100``, which overflows for long quotes.
* ``resize`` to a fixed 1200x800 stretches any photo that is not 3:2.
* Text was wrapped at a fixed 40 characters and the font size never changed,
  so a long quote simply ran off the canvas.

This renders on a cover-crop background, wraps on measured width, and shrinks
the font until the block fits.

Rendering is the most CPU-hungry thing the droplet does -- far more than the
scheduler this app deliberately keeps idle -- so cards are rendered lazily at
post time, cached by content, and produced in a worker thread so the event
loop keeps serving.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat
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

#: Width the background is scanned at when looking for a quiet band. The scan
#: only needs the broad shape of the picture; doing it full size would cost
#: more than the render it is helping.
SCAN_WIDTH = 160
#: How many candidate positions to score.
BAND_STEPS = 16
#: Weight of the pull toward the middle. Enough to settle a flat background on
#: the centre, not enough to drag text back onto a face.
CENTRE_BIAS = 12.0


@dataclass
class CardRender:
    """What one render actually did."""

    path: Path
    #: False when the background photo could not be decoded and the card fell
    #: back to a plain one. The caller cannot infer this from author_image_id:
    #: that only says a photo was *selected*.
    background_used: bool


@dataclass
class RenderedCard:
    path: Path
    author_image_id: int | None
    cached: bool = False
    #: Whether the selected photo actually made it onto the card.
    background_used: bool = False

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
    """Scale and centre-crop to exactly fill the canvas, preserving aspect.

    The spec resized straight to the target, which distorts any photo whose
    aspect ratio differs -- faces end up stretched.

    Crops first, then resizes, which is the same pixels as the other order but
    never builds the oversized intermediate. Scaling up to cover and cropping
    afterwards multiplies the overflowing side by the ratio mismatch: a
    10000x1 PNG -- 114 bytes, and accepted by every upload check -- asked for a
    12,000,000 x 1200 intermediate, or 43 GB, which is the OOM killer taking
    uvicorn and the in-process scheduler with it.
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


def _calmest_band(
    background: Image.Image, block_height: int, top_limit: int, bottom_limit: int
) -> int:
    """Where to put the text so it lands on the quietest part of the picture.

    The text used to be centred unconditionally, which on a portrait photo
    means straight across the subject's face. This scores candidate positions
    by how much is going on behind them and takes the calmest.
    """
    span = bottom_limit - block_height - top_limit
    if span <= 0:
        return top_limit

    scale = SCAN_WIDTH / background.width
    small = background.convert("L").resize(
        (SCAN_WIDTH, max(1, round(background.height * scale))),
        Image.Resampling.BILINEAR,
    )
    edges = small.filter(ImageFilter.FIND_EDGES)

    middle = top_limit + span / 2
    best_y = top_limit
    best_score: float | None = None

    for step in range(BAND_STEPS + 1):
        y = top_limit + round(span * step / BAND_STEPS)
        top = round(y * scale)
        bottom = min(small.height, round((y + block_height) * scale))
        if bottom - top < 1:
            continue

        box = (0, top, small.width, bottom)
        # Edge energy catches detail; the spread catches a strong light-to-dark
        # transition that would swallow half a line even where it is smooth.
        detail = ImageStat.Stat(edges.crop(box)).mean[0]
        spread = ImageStat.Stat(small.crop(box)).stddev[0]
        drift = abs(y - middle) / max(1.0, span) * CENTRE_BIAS

        score = detail + spread + drift
        if best_score is None or score < best_score:
            best_y, best_score = y, score

    return best_y


def _scrim(
    width: int,
    height: int,
    *,
    focus_top: int,
    focus_height: int,
    strength: int = 150,
) -> Image.Image:
    """A soft darkening behind wherever the text actually ended up.

    Anchored to the text block rather than to the middle of the canvas: once
    the text can move to a quiet band, a fixed centre darkening would be
    shading the wrong part of the photo.
    """
    gradient = Image.new("L", (1, height))
    centre = focus_top + focus_height / 2
    half = focus_height / 2
    falloff = max(1.0, focus_height * 0.75)

    for y in range(height):
        beyond = max(0.0, abs(y - centre) - half)
        gradient.putpixel((0, y), int(strength * max(0.0, 1.0 - beyond / falloff)))

    alpha = gradient.resize((width, height))
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    layer.putalpha(alpha)
    return layer


def _plain_background(width: int, height: int) -> Image.Image:
    """The no-photo fallback: a soft vertical gradient.

    A flat fill read as a rendering failure, which matters because an author
    with no photo uploaded is the normal case, not the exception.
    """
    top, bottom = (34, 39, 54), (16, 18, 27)
    column = Image.new("RGB", (1, height))
    for y in range(height):
        position = y / max(1, height - 1)
        column.putpixel(
            (0, y),
            tuple(round(top[i] + (bottom[i] - top[i]) * position) for i in range(3)),
        )
    return column.resize((width, height), Image.Resampling.BILINEAR)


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
    quote_id: int, author_image_id: int | None, preset: str, text: str
) -> str:
    digest = hashlib.sha256(
        f"{quote_id}|{author_image_id}|{preset}|{text}".encode()
    ).hexdigest()[:16]
    return f"quote-{quote_id}-{preset}-{digest}.png"


def render_card_sync(
    *,
    quote_text: str,
    author_name: str | None,
    background_path: Path | None,
    output_path: Path,
    preset: str = "square",
) -> CardRender:
    """Render one card. Pure CPU work -- called in a worker thread."""
    width, height = PRESETS[normalise_preset(preset)]
    background_used = False

    if background_path and Path(background_path).is_file():
        try:
            with Image.open(background_path) as source:
                # Checked before convert(), which is what decodes the pixels.
                # Pillow's own bomb guard allows 89 MP -- 268 MB once it is RGB
                # -- which a 1 GB droplet running MySQL cannot spare.
                pixels = source.width * source.height
                if pixels > MAX_SOURCE_PIXELS:
                    raise _SourceTooLarge(
                        f"{source.width}x{source.height} is {pixels / 1e6:.0f} MP, "
                        f"over the {MAX_SOURCE_PIXELS / 1e6:.0f} MP limit"
                    )
                canvas = _cover_crop(source.convert("RGB"), width, height)
            # Push the photo back so the text sits clearly in front of it.
            canvas = canvas.filter(ImageFilter.GaussianBlur(radius=2))
            canvas = ImageEnhance.Brightness(canvas).enhance(0.72)
            background_used = True
        except (OSError, _SourceTooLarge, Image.DecompressionBombError) as exc:
            logger.warning(
                "Could not use %s as a background (%s); falling back to a plain one.",
                background_path,
                exc,
            )
            canvas = _plain_background(width, height)
    else:
        canvas = _plain_background(width, height)

    canvas = canvas.convert("RGBA")
    draw = ImageDraw.Draw(canvas)

    margin = int(width * 0.09)
    max_text_width = width - (margin * 2)
    # Reserve room for the attribution line and the decorative quote mark.
    max_text_height = int(height * 0.62)

    quote_font_path = _find_font(FONT_CANDIDATES_BOLD)
    author_font = _load_font(FONT_CANDIDATES_REGULAR, max(22, int(width * 0.034)))

    body = quote_text.strip().strip('"“”')
    font, lines, line_height = _fit_text(
        draw,
        body,
        quote_font_path,
        max_text_width,
        max_text_height,
        start_size=int(width * 0.062),
        min_size=max(16, int(width * 0.018)),
    )

    text_block_height = line_height * len(lines)
    attribution = f"— {author_name}" if author_name else ""
    attribution_gap = int(height * 0.045)
    attribution_height = (
        draw.textbbox((0, 0), attribution, font=author_font)[3] if attribution else 0
    )

    # Decorative opening quotation mark, centred above the text. Centred
    # rather than left-aligned: everything else on the card is centred, and a
    # lone mark off to one side reads as a mistake.
    mark_size = int(width * 0.11)
    mark_offset = int(mark_size * 0.95)

    total_height = text_block_height + (
        attribution_gap + attribution_height if attribution else 0
    )
    # The mark sits above the text, so its height has to be part of what gets
    # placed -- otherwise the whole composition rides high on the canvas.
    composition_height = total_height + mark_offset

    if background_used:
        # Let the picture decide where the words go.
        composition_top = _calmest_band(
            canvas, composition_height, margin // 2, height - margin // 2
        )
    else:
        composition_top = (height - composition_height) // 2

    start_y = composition_top + mark_offset

    # Only now is it known which part of the photo needs holding back.
    canvas.alpha_composite(
        _scrim(
            width,
            height,
            focus_top=composition_top,
            focus_height=composition_height,
        )
    )
    draw = ImageDraw.Draw(canvas)

    mark_y = start_y - mark_offset
    # >=, not >: the band search is allowed to place the composition flush
    # against its top limit, and a strict test would drop the mark there.
    if mark_y >= margin // 2:
        mark_font = _load_font(FONT_CANDIDATES_BOLD, mark_size)
        mark_width = draw.textlength("“", font=mark_font)
        draw.text(
            ((width - mark_width) / 2, mark_y),
            "“",
            font=mark_font,
            fill=(255, 255, 255, 105),
        )

    y = start_y
    for line in lines:
        line_width = draw.textlength(line, font=font)
        x = (width - line_width) / 2
        # A soft shadow keeps the text legible over a busy photo.
        draw.text((x + 2, y + 2), line, font=font, fill=(0, 0, 0, 130))
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255))
        y += line_height

    if attribution:
        y += attribution_gap
        attribution_width = draw.textlength(attribution, font=author_font)
        x = (width - attribution_width) / 2
        draw.text((x + 1, y + 1), attribution, font=author_font, fill=(0, 0, 0, 120))
        draw.text((x, y), attribution, font=author_font, fill=(235, 235, 240, 255))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(output_path, "PNG", optimize=True)
    return CardRender(path=output_path, background_used=background_used)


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
    from services import quote_service

    author_name = quote.author.name if quote.author else None

    background: Path | None = None
    author_image_id: int | None = None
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
            else:
                logger.warning(
                    "Author image %s is recorded but missing at %s",
                    image.id,
                    image.image_path,
                )

    settings.ensure_media_dirs()
    preset = normalise_preset(preset)
    filename = _cache_key(quote.id, author_image_id, preset, quote.text)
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
    )


def prune_generated(older_than_days: int = 30) -> int:
    """Delete cached cards older than N days. Returns how many went."""
    import time

    cutoff = time.time() - (older_than_days * 86400)
    removed = 0

    if not settings.generated_dir.is_dir():
        return 0

    for path in settings.generated_dir.glob("quote-*.png"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)

    return removed
