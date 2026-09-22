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


async def test_a_recorded_photo_that_is_missing_on_disk_is_skipped(
    session, quotes, author, tmp_path, monkeypatch
):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    session.add(AuthorImage(author_id=author.id, image_path="/no/such/photo.jpg"))
    await session.commit()

    card = await image_service.render_quote_card(session, quote=quotes[0])
    # Falls back to a plain background rather than failing the post.
    assert card.author_image_id is None
    assert card.path.is_file()


def test_prune_removes_only_old_cards(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)
    generated = tmp_path / "generated"
    generated.mkdir(parents=True)

    fresh = generated / "quote-1-square-aaaa.png"
    stale = generated / "quote-2-square-bbbb.png"
    fresh.write_bytes(b"x")
    stale.write_bytes(b"x")

    old = time.time() - (40 * 86400)
    os.utime(stale, (old, old))

    assert image_service.prune_generated(older_than_days=30) == 1
    assert fresh.is_file()
    assert not stale.exists()
