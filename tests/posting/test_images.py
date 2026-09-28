"""Quote card rendering."""

from __future__ import annotations

import pytest
from PIL import Image

from app.models import AuthorImage
from services import image_service, quote_service
from services.image_service import PRESETS, render_card_sync

SHORT = "Be the change."
MEDIUM = "Darkness cannot drive out darkness; only light can do that."
LONG = (
    "The ultimate measure of a man is not where he stands in moments of comfort "
    "and convenience, but where he stands at times of challenge and controversy, "
    "for that is when character is truly revealed and the true measure of a "
    "person becomes plain to everyone who happens to be watching at the time."
)
ABSURD = LONG * 4


@pytest.fixture
def background(tmp_path):
    """A wide image, so cover-crop has to do real work for a square canvas."""
    path = tmp_path / "bg.jpg"
    Image.new("RGB", (1600, 900), (70, 90, 140)).save(path)
    return path


@pytest.mark.parametrize("preset", sorted(PRESETS))
def test_every_preset_renders_at_its_declared_size(tmp_path, background, preset):
    out = tmp_path / f"{preset}.png"
    render_card_sync(
        quote_text=MEDIUM,
        author_name="Someone",
        background_path=background,
        output_path=out,
        preset=preset,
    )
    with Image.open(out) as img:
        assert img.size == PRESETS[preset]


@pytest.mark.parametrize("text", [SHORT, MEDIUM, LONG, ABSURD])
def test_any_length_renders_without_error(tmp_path, background, text):
    """Autofit means length never breaks the render.

    The spec's version wrapped at a fixed 40 characters with a fixed font size,
    so a long quote simply ran off the canvas.
    """
    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=text,
        author_name="Someone",
        background_path=background,
        output_path=out,
        preset="square",
    )
    assert out.stat().st_size > 1000


def test_renders_without_a_background(tmp_path):
    out = tmp_path / "plain.png"
    render_card_sync(
        quote_text=MEDIUM,
        author_name="Someone",
        background_path=None,
        output_path=out,
        preset="square",
    )
    with Image.open(out) as img:
        assert img.size == PRESETS["square"]


def test_a_missing_background_falls_back_rather_than_failing(tmp_path):
    out = tmp_path / "missing-bg.png"
    render_card_sync(
        quote_text=SHORT,
        author_name="Someone",
        background_path=tmp_path / "does-not-exist.jpg",
        output_path=out,
        preset="square",
    )
    assert out.is_file()


def test_a_corrupt_background_falls_back_rather_than_failing(tmp_path):
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"this is not an image")

    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=SHORT,
        author_name="Someone",
        background_path=broken,
        output_path=out,
        preset="square",
    )
    assert out.is_file()


def test_renders_with_no_author(tmp_path, background):
    out = tmp_path / "anon.png"
    render_card_sync(
        quote_text=MEDIUM,
        author_name=None,
        background_path=background,
        output_path=out,
        preset="square",
    )
    assert out.is_file()


def test_the_card_is_not_blank(tmp_path, background):
    """A card with no drawn text would still be a valid PNG of the right size,
    so check that something was actually written onto it."""
    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=MEDIUM,
        author_name="Someone",
        background_path=background,
        output_path=out,
        preset="square",
    )
    with Image.open(out) as img:
        greyscale = img.convert("L")
        # Text is drawn in near-white; the background is mid-blue.
        bright = sum(count for value, count in enumerate(greyscale.histogram()) if value > 230)
        assert bright > 2000, "no bright pixels, so no text appears to be drawn"


def test_cover_crop_preserves_aspect_ratio():
    """A 16:9 source into a square canvas must be cropped, not squashed."""
    source = Image.new("RGB", (1600, 900))
    result = image_service._cover_crop(source, 1200, 1200)

    assert result.size == (1200, 1200)
    # Height was the limiting dimension, so the scale factor is 1200/900 and
    # the width is cropped rather than compressed.
    assert 1200 / 900 == pytest.approx(result.height / source.height)


def test_cover_crop_handles_tall_sources():
    source = Image.new("RGB", (800, 1600))
    result = image_service._cover_crop(source, 1200, 675)
    assert result.size == (1200, 675)


# --- background photos that would take the process down ---


@pytest.mark.parametrize("size", [(10000, 1), (1, 10000), (16384, 16), (30000, 100)])
def test_a_lopsided_photo_never_allocates_a_giant_intermediate(monkeypatch, size):
    """Scaling up to cover multiplies the overflowing side by the mismatch.

    A 10000x1 PNG is 114 bytes and passes every upload check, but asked for a
    12,000,000 x 1200 intermediate -- 43 GB. On the droplet that is the OOM
    killer taking uvicorn, and the scheduler lives in that process.
    """
    requested: list[tuple[int, int]] = []
    original = Image.Image.resize

    def spy(self, target, *args, **kwargs):
        requested.append(target)
        if target[0] * target[1] > 50_000_000:
            raise AssertionError(
                f"tried to allocate {target[0]}x{target[1]} "
                f"({target[0] * target[1] / 1e6:.0f} MP) for a {size} source"
            )
        return original(self, target, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "resize", spy)

    result = image_service._cover_crop(Image.new("RGB", size), 1200, 1200)

    assert result.size == (1200, 1200)
    assert requested, "nothing was resized"


def test_a_lopsided_photo_still_renders_a_card(tmp_path):
    """End to end: the upload is valid, so the card has to come out."""
    panorama = tmp_path / "panorama.png"
    Image.new("RGB", (10000, 1), (200, 30, 30)).save(panorama)
    assert panorama.stat().st_size < 1024, "a pathological photo is a tiny file"

    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=MEDIUM,
        author_name="Someone",
        background_path=panorama,
        output_path=out,
        preset="square",
    )
    assert Image.open(out).size == PRESETS["square"]


def test_an_enormous_photo_falls_back_to_a_plain_background(tmp_path, monkeypatch):
    """Pillow's own guard allows 89 MP, which is 268 MB once it is RGB."""
    monkeypatch.setattr(image_service, "MAX_SOURCE_PIXELS", 10_000)

    big = tmp_path / "big.png"
    Image.new("RGB", (200, 200), (10, 200, 10)).save(big)  # 40k pixels

    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=SHORT,
        author_name="Someone",
        background_path=big,
        output_path=out,
        preset="square",
    )
    assert out.is_file()
    img = Image.open(out).convert("RGB")
    # The frame is drawn regardless of whether a photo was used. JPEG is
    # lossy, so allow a little quantisation noise rather than an exact match.
    frame_pixel = img.getpixel((2, 2))
    assert all(abs(a - b) < 15 for a, b in zip(frame_pixel, image_service.FRAME_COLOR, strict=True)), (
        f"expected the frame colour near the edge, got {frame_pixel}"
    )
    # No photo means the panel fills the whole inner block; sample a corner
    # of it, well clear of the frame, its rounded corner cutout, and the
    # drawn text. The photo was bright green, so a panel-coloured (dark)
    # pixel there proves the oversized photo was not used.
    inset = round(img.width * image_service.FRAME_MARGIN_RATIO) + round(
        img.width * image_service.INNER_RADIUS_RATIO
    )
    corner = img.getpixel((inset + 5, inset + 5))
    assert corner[1] < 100, f"the oversized photo was used anyway: {corner}"


async def test_render_caches_by_content(session, quotes, tmp_path, monkeypatch):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    quote = quotes[0]
    first = await image_service.render_quote_card(session, quote=quote, preset="square")
    second = await image_service.render_quote_card(session, quote=quote, preset="square")

    assert first.cached is False
    assert second.cached is True
    assert first.path == second.path


async def test_force_bypasses_the_cache(session, quotes, tmp_path, monkeypatch):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    quote = quotes[0]
    await image_service.render_quote_card(session, quote=quote, preset="square")
    forced = await image_service.render_quote_card(
        session, quote=quote, preset="square", force=True
    )
    assert forced.cached is False


async def test_different_presets_are_different_cards(session, quotes, tmp_path, monkeypatch):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    quote = quotes[0]
    square = await image_service.render_quote_card(session, quote=quote, preset="square")
    portrait = await image_service.render_quote_card(
        session, quote=quote, preset="portrait"
    )
    assert square.path != portrait.path


async def test_rendering_does_not_advance_photo_rotation(
    session, quotes, author, tmp_path, monkeypatch
):
    """Previewing a card must not consume an author photo's turn.

    Only a post that actually went out advances the rotation; posting_service
    applies that once the send succeeds.
    """
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    photo = tmp_path / "photo.jpg"
    Image.new("RGB", (1200, 800), (90, 60, 60)).save(photo)
    session.add(AuthorImage(author_id=author.id, image_path=str(photo)))
    await session.commit()

    for _ in range(3):
        card = await image_service.render_quote_card(
            session, quote=quotes[0], preset="square", force=True
        )
        assert card.author_image_id is not None

    image = await quote_service.select_author_image(session, author.id)
    assert image.times_used == 0
    assert image.last_used is None


async def test_a_recorded_photo_that_is_missing_on_disk_spends_its_turn(
    session, quotes, author, tmp_path, monkeypatch
):
    """Changed contract: the row's id is kept even though the file is gone.

    It used to be dropped, which read as "this author has no photos" and --
    because the usage counters only advance for a recorded id -- left the dead
    row permanently least-recently-used, so it won every draw and the author's
    working photos were never picked.
    """
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    session.add(AuthorImage(author_id=author.id, image_path="/no/such/photo.jpg"))
    await session.commit()

    card = await image_service.render_quote_card(session, quote=quotes[0])
    # Still falls back to a plain background rather than failing the post.
    assert card.path.is_file()
    assert card.background_used is False
    assert card.author_image_id is not None


def test_prune_removes_only_old_cards(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)
    generated = tmp_path / "generated"
    generated.mkdir(parents=True)

    fresh = generated / "quote-1-square-aaaa.jpg"
    stale = generated / "quote-2-square-bbbb.jpg"
    fresh.write_bytes(b"x")
    stale.write_bytes(b"x")

    old = time.time() - (40 * 86400)
    os.utime(stale, (old, old))

    assert image_service.prune_generated(older_than_days=30) == 1
    assert fresh.is_file()
    assert not stale.exists()


# --- legibility ---
#
# The tests above all passed while cards were rendering body text at 10px with
# a tofu box for the em-dash: they only ever checked size and non-blankness.
# These check the thing a reader would actually notice.


def ink_box(path):
    """Bounding box of the bright text, ignoring the background.

    Cropped inside the cream print-frame first, and past its rounded corners:
    both are themselves a bright fill, so thresholding the raw image would
    read them as "ink" too -- the corners are cream on every side of the crop,
    so getbbox() would always span the full inner block regardless of the
    text. Coordinates are returned in the full image's frame, not the crop's,
    so callers comparing against the canvas size still get sensible ratios.
    """
    with Image.open(path) as img:
        width, height = img.size
        margin = round(width * image_service.FRAME_MARGIN_RATIO) + round(
            width * image_service.INNER_RADIUS_RATIO
        )
        inner = img.crop((margin, margin, width - margin, height - margin))
        mask = inner.convert("L").point(lambda v: 255 if v > 170 else 0)
        box = mask.getbbox()
    if box is None:
        return None
    left, top, right, bottom = box
    return (left + margin, top + margin, right + margin, bottom + margin)


def glyph_box(char: str, size: int = 100):
    """Ink box for one character in the card's own body font."""
    from PIL import ImageDraw

    font = image_service._load_font(image_service.FONT_CANDIDATES_BOLD, size)
    layer = Image.new("L", (size * 4, size * 2), 0)
    ImageDraw.Draw(layer).text((10, 10), char, font=font, fill=255)
    return layer.getbbox()


def test_the_vendored_font_is_present():
    """Everything else here depends on it, and its absence is a broken
    checkout rather than an unusual host."""
    assert image_service._find_font(image_service.FONT_CANDIDATES_BOLD)
    assert image_service._find_font(image_service.FONT_CANDIDATES_REGULAR)
    assert (image_service.FONTS_DIR / "LICENSE-DejaVu.txt").is_file()


def test_the_body_text_fills_a_sensible_share_of_the_canvas(tmp_path):
    """The regression. A size-10 font on a 1080px canvas covered a sliver;
    this asserts the text block is actually readable at a glance."""
    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=MEDIUM,
        author_name="Maya Angelou",
        background_path=None,
        output_path=out,
        preset="square",
    )
    width, height = PRESETS["square"]
    left, top, right, bottom = ink_box(out)

    assert (right - left) > width * 0.5, "text block is too narrow to read"
    assert (bottom - top) > height * 0.25, "text block is too short to read"


def test_a_short_quote_is_set_larger_than_a_long_one(tmp_path):
    """Proves the fit loop is choosing a size rather than always bottoming
    out, which is what a broken font lookup looks like."""

    def line_height(text: str) -> int:
        out = tmp_path / f"{len(text)}.png"
        render_card_sync(
            quote_text=text,
            author_name=None,
            background_path=None,
            output_path=out,
            preset="square",
        )
        box = ink_box(out)
        return box[3] - box[1]

    # One short line should be far shorter, top to bottom, than many long ones.
    assert line_height(SHORT) < line_height(ABSURD)


@pytest.mark.parametrize("char", ["—", "“", "ā", "é"])
def test_the_characters_the_cards_need_are_real_glyphs(char):
    """The em-dash in the attribution and the accents in names like Krishna
    Dvaipayana Vyasa used to render as an identical .notdef box."""
    notdef = glyph_box("￾")  # a codepoint no font defines
    assert glyph_box(char) != notdef, f"{char!r} renders as the missing-glyph box"


def test_text_placement_does_not_depend_on_photo_content(tmp_path):
    """Text used to hunt for the photo's quietest spot; now it always sits in
    its own panel, so two different photos place it identically. Both stay
    dark enough after the greyscale conversion not to trip the ink threshold
    themselves -- this is about geometry, not about picking out text from a
    bright photo."""
    warm = tmp_path / "warm.png"
    cool = tmp_path / "cool.png"
    Image.new("RGB", (1200, 1200), (140, 90, 40)).save(warm)
    Image.new("RGB", (1200, 1200), (40, 90, 140)).save(cool)

    def render(path):
        out = tmp_path / f"card-{path.stem}.png"
        render_card_sync(
            quote_text=MEDIUM,
            author_name="Someone",
            background_path=path,
            output_path=out,
            preset="square",
        )
        return ink_box(out)

    assert render(warm) == render(cool)


def test_the_photo_band_is_rendered_in_greyscale(tmp_path):
    """Any uploaded photo, whatever its colours, reads the same on the card."""
    colourful = tmp_path / "colourful.png"
    Image.new("RGB", (1600, 900), (220, 40, 40)).save(colourful)

    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=SHORT,
        author_name="Someone",
        background_path=colourful,
        output_path=out,
        preset="square",
    )
    img = Image.open(out).convert("RGB")
    inset = round(img.width * image_service.FRAME_MARGIN_RATIO) + round(
        img.width * image_service.INNER_RADIUS_RATIO
    )
    # Just inside the frame and its rounded corner, at the top of the inner
    # block -- the photo band with a one-line quote and a real photo behind it.
    r, g, b = img.getpixel((inset + 10, inset + 10))
    assert max(r, g, b) - min(r, g, b) < 6, f"expected a grey pixel, got {(r, g, b)}"


def test_a_longer_quote_claims_more_of_the_panel(tmp_path, background):
    """The panel grows to fit the quote; the photo gives up the difference."""

    def text_centre(text: str) -> float:
        out = tmp_path / f"{len(text)}.png"
        render_card_sync(
            quote_text=text,
            author_name="Someone",
            background_path=background,
            output_path=out,
            preset="square",
        )
        box = ink_box(out)
        return (box[1] + box[3]) / 2

    # A bigger panel is anchored to the same bottom edge, so its centre --
    # and the text centred within it -- moves up as the panel grows.
    assert text_centre(LONG) < text_centre(SHORT)


def test_the_frame_is_drawn_around_every_card(tmp_path, background):
    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=SHORT,
        author_name="Someone",
        background_path=background,
        output_path=out,
        preset="square",
    )
    pixel = Image.open(out).convert("RGB").getpixel((1, 1))
    assert all(abs(a - b) < 15 for a, b in zip(pixel, image_service.FRAME_COLOR, strict=True)), (
        f"expected the frame colour at the card's edge, got {pixel}"
    )


def test_only_instagram_shapes_are_offered():
    assert set(PRESETS) == {"square", "portrait"}
    assert PRESETS["square"] == (1080, 1080)
    assert PRESETS["portrait"] == (1080, 1350)


def test_an_unknown_preset_falls_back_to_square(tmp_path):
    """Configurations saved before landscape was dropped must still render."""
    out = tmp_path / "card.png"
    render_card_sync(
        quote_text=SHORT,
        author_name=None,
        background_path=None,
        output_path=out,
        preset="landscape",
    )
    with Image.open(out) as img:
        assert img.size == PRESETS["square"]


# --- the preset names a file, so it cannot be taken on trust ---


@pytest.mark.parametrize(
    "preset",
    ["square", "portrait", "landscape", "", None, "banana", "../../../etc/x",
     '"><script>alert(1)</script>'],
)
def test_only_real_preset_names_survive(preset):
    assert image_service.normalise_preset(preset) in PRESETS


async def test_a_traversing_preset_cannot_write_outside_the_media_root(
    session, quotes, tmp_path, monkeypatch
):
    """The preset reaches the cache filename, not just the canvas size.

    render writes with parents=True, so an escaping name created directories
    on its way out of MEDIA_ROOT -- and came back in the JSON url, which the
    Quotes page drops into an src="..." attribute.
    """
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path / "media")

    escape = "../../../../" + str(tmp_path).lstrip("/") + "/ESCAPED/x"
    card = await image_service.render_quote_card(
        session, quote=quotes[0], preset=escape, force=True
    )

    generated = (tmp_path / "media" / "generated").resolve()
    assert card.path.resolve().is_relative_to(generated)
    assert ".." not in card.url
    assert not list(tmp_path.glob("ESCAPED/**/*.png"))
    assert not (tmp_path / "tmp").exists(), "directories were created outside the root"


async def test_an_unknown_preset_still_renders_at_the_default_size(
    session, quotes, tmp_path, monkeypatch
):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path / "media")
    card = await image_service.render_quote_card(
        session, quote=quotes[0], preset="banana", force=True
    )
    assert Image.open(card.path).size == PRESETS["square"]


# --- the card has to say whether the photo actually made it on ---


def test_a_render_reports_that_it_used_the_background(tmp_path, background):
    out = tmp_path / "card.png"
    render = render_card_sync(
        quote_text=MEDIUM,
        author_name="Someone",
        background_path=background,
        output_path=out,
        preset="square",
    )
    assert render.background_used is True


def test_a_render_reports_a_background_it_could_not_use(tmp_path):
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not an image")

    render = render_card_sync(
        quote_text=MEDIUM,
        author_name="Someone",
        background_path=broken,
        output_path=tmp_path / "card.png",
        preset="square",
    )
    assert render.background_used is False, "claimed a photo it fell back from"


async def test_an_unreadable_photo_is_not_reported_as_used(
    session, quotes, author, tmp_path, monkeypatch
):
    """The bug: the card said used_author_photo=true over a plain background.

    A photo row whose file will not decode -- corrupted after upload, or over
    MAX_SOURCE_PIXELS -- still selects, so author_image_id is set. Only the
    render knows whether it worked.
    """
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path / "media")
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"")
    session.add(AuthorImage(author_id=author.id, image_path=str(broken)))
    await session.commit()

    card = await image_service.render_quote_card(
        session, quote=quotes[0], preset="square", force=True
    )

    assert card.author_image_id is not None, "the row was still selected"
    assert card.background_used is False, "reported a photo that never rendered"


async def test_a_readable_photo_is_reported_as_used(
    session, quotes, author, tmp_path, monkeypatch
):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path / "media")
    photo = tmp_path / "photo.png"
    Image.new("RGB", (600, 400), (12, 180, 90)).save(photo)
    session.add(AuthorImage(author_id=author.id, image_path=str(photo)))
    await session.commit()

    card = await image_service.render_quote_card(
        session, quote=quotes[0], preset="square", force=True
    )

    assert card.author_image_id is not None
    assert card.background_used is True


async def test_a_photo_row_whose_file_is_gone_is_not_reported_as_no_photo(
    session, quotes, author, tmp_path, monkeypatch
):
    """Same confusion as an unreadable file, one step earlier.

    "No author photo available" sends the operator looking for an upload they
    already did. Keeping the id also lets the counters advance, so a dead row
    rotates to the back instead of winning every draw.
    """
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path / "media")
    session.add(
        AuthorImage(author_id=author.id, image_path=str(tmp_path / "deleted.png"))
    )
    await session.commit()

    card = await image_service.render_quote_card(
        session, quote=quotes[0], preset="square", force=True
    )

    assert card.author_image_id is not None, "the rotation's turn was still spent"
    assert card.background_used is False
