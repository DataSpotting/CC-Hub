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
the operator's own site) with the author's photo -- scaled to fit whole,
never cropped -- sitting on the left of it and the quote in white on the
right; wherever the photo does not reach, the same gradient shows through
rather than a seam. Text wraps on measured width and shrinks until the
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
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps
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

#: The photo's box is the left half of the canvas. The whole canvas is
#: gradient-filled first (see _gradient), so wherever the photo -- scaled to
#: fit whole, never cropped -- does not reach, the same continuous image
#: shows through rather than a seam against a flat fill.
PHOTO_BOX_WIDTH_RATIO = 0.5
TEXT_SIDE_PADDING_RATIO = 0.05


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


def _contain_fit(image: Image.Image, box_width: int, box_height: int) -> Image.Image:
    """Scale to fit entirely inside a box, preserving aspect -- never crops.

    The spec resized straight to a fixed target, which distorts any photo
    whose aspect ratio differs, and an earlier version of this renderer
    cover-cropped to fill a box exactly -- fine for a wide band, but a tall
    portrait photo cropped into a short, wide band can only ever show a
    fraction of the source's height, cutting off the top of the head or the
    chin no matter where the crop is centred. Fitting the whole photo inside
    its box instead means it is sometimes smaller than the box on one axis,
    but never cut.

    The scale factor is always <= 1 in each dimension by construction, so
    unlike a scale-to-cover-then-crop step, this can never build an oversized
    intermediate from a lopsided source image.
    """
    scale = min(box_width / image.width, box_height / image.height)
    new_width = max(1, round(image.width * scale))
    new_height = max(1, round(image.height * scale))
    return image.resize((new_width, new_height), Image.Resampling.LANCZOS)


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
    return f"quote-{quote_id}-{preset}-{digest}.jpg"


def render_card_sync(
    *,
    quote_text: str,
    author_name: str | None,
    background_path: Path | None,
    output_path: Path,
    preset: str = "square",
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
                source = opened.convert("RGB").copy()
        except (OSError, _SourceTooLarge, Image.DecompressionBombError) as exc:
            logger.warning(
                "Could not use %s as a background (%s); falling back to the "
                "plain gradient.",
                background_path,
                exc,
            )
            source = None

    canvas = _gradient(width, height, PHOTO_TINT_HIGHLIGHT, GRADIENT_END_COLOR)

    background_used = False
    photo_box_width = round(width * PHOTO_BOX_WIDTH_RATIO)
    if source is not None:
        fitted = _contain_fit(source, photo_box_width, height)
        tinted = ImageOps.colorize(
            fitted.convert("L"), black=PHOTO_TINT_SHADOW, white=PHOTO_TINT_HIGHLIGHT
        )
        paste_x = (photo_box_width - tinted.width) // 2
        paste_y = (height - tinted.height) // 2
        canvas.paste(tinted, (paste_x, paste_y))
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

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, "JPEG", quality=92)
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

    for path in settings.generated_dir.glob("quote-*.jpg"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)

    return removed
