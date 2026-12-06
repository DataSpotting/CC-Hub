"""The credit line printed on a quote card for a CC BY photo."""

from __future__ import annotations

import pytest
from PIL import Image, ImageChops

from hub.posting.config import settings
from hub.posting.models import AuthorImage, Quote
from hub.posting.services import image_service
from hub.posting.services.image_service import (
    _cache_key,
    attribution_line,
    needs_attribution,
    render_card_sync,
)


@pytest.mark.parametrize(
    ("licence", "owed"),
    [
        ("CC BY 4.0", True),
        ("CC BY-SA 3.0", True),
        ("cc by-sa 2.5", True),
        ("CC-BY-4.0", True),
        ("CC0", False),
        ("Public domain", False),
        ("PD-old-70", False),
        ("CC BY-NC 4.0", True),  # never imported, but if present it still owes credit
        ("", False),
        (None, False),
    ],
)
def test_which_licences_owe_a_credit(licence, owed):
    assert needs_attribution(licence) is owed


def test_the_credit_line_names_the_photographer_and_licence():
    assert attribution_line("Jane Doe", "CC BY-SA 4.0") == "Photo: Jane Doe, CC BY-SA 4.0"
    assert attribution_line("  Jane\n Doe ", "CC BY 3.0") == "Photo: Jane Doe, CC BY 3.0"
    assert attribution_line(None, "CC BY 4.0") == "Photo: CC BY 4.0"
    assert attribution_line("Jane Doe", "CC0") is None
    assert attribution_line("Jane Doe", None) is None


def test_a_long_credit_is_cut_to_a_name():
    line = attribution_line("A" * 200, "CC BY 4.0")
    assert len(line) < 70 and "…" in line and line.endswith("CC BY 4.0")


def test_the_cache_key_only_changes_when_a_credit_is_present():
    plain = _cache_key(1, 2, "square", "text", "t")
    assert _cache_key(1, 2, "square", "text", "t", "") == plain  # old cards stay cached
    assert _cache_key(1, 2, "square", "text", "t", "Photo: A, CC BY 4.0") != plain
    assert _cache_key(1, 2, "square", "text", "t", "Photo: B, CC BY 4.0") != _cache_key(
        1, 2, "square", "text", "t", "Photo: A, CC BY 4.0"
    )


def _photo(path, size=(900, 900)):
    Image.new("RGB", size, (90, 120, 160)).save(path, "JPEG")
    return path


def _render(tmp_path, name, *, photo, credit):
    out = tmp_path / name
    render = render_card_sync(
        quote_text="A short quote for the card.",
        author_name="Someone",
        background_path=photo,
        output_path=out,
        photo_credit=credit,
    )
    return render, Image.open(out).convert("RGB")


def test_the_credit_is_drawn_bottom_left_inside_the_photo_and_nothing_else_changes(tmp_path):
    photo = _photo(tmp_path / "p.jpg")
    _, without = _render(tmp_path, "a.jpg", photo=photo, credit=None)
    _, with_credit = _render(tmp_path, "b.jpg", photo=photo, credit="Photo: Jane Doe, CC BY 4.0")

    assert with_credit.size == without.size
    box = ImageChops.difference(without, with_credit).getbbox()
    assert box is not None, "the credit left no ink"

    width, height = without.size
    left, top, right, bottom = box
    assert left >= 0 and bottom <= height and right <= width // 2  # photo half only
    assert top > height * 0.85 and left < width * 0.2  # bottom-left corner
    assert bottom - top < height * 0.06  # a small line, not a banner


def test_no_credit_is_drawn_when_the_photo_did_not_render(tmp_path):
    missing = tmp_path / "nope.jpg"
    render, card = _render(tmp_path, "c.jpg", photo=missing, credit="Photo: Jane, CC BY 4.0")
    _, plain = _render(tmp_path, "d.jpg", photo=missing, credit=None)

    assert render.background_used is False
    assert ImageChops.difference(card, plain).getbbox() is None  # a credit under nothing


def test_a_very_long_credit_stays_inside_the_photo_half(tmp_path):
    photo = _photo(tmp_path / "p.jpg")
    _, plain = _render(tmp_path, "e.jpg", photo=photo, credit=None)
    _, long = _render(tmp_path, "f.jpg", photo=photo, credit="Photo: " + "W" * 300 + ", CC BY 4.0")

    left, _top, right, _bottom = ImageChops.difference(plain, long).getbbox()
    assert right <= plain.size[0] // 2 and left >= 0


# --- wiring through render_quote_card ---


@pytest.fixture
def spy(monkeypatch):
    calls = []
    real = image_service.render_card_sync

    def wrapper(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(image_service, "render_card_sync", wrapper)
    return calls


async def _quote_with_photo(session, author, tmp_path, **image_fields):
    photo = _photo(tmp_path / "author.jpg")
    session.add(AuthorImage(author_id=author.id, image_path=str(photo), **image_fields))
    quote = Quote(text="Wired through the renderer.", author_id=author.id, status="active")
    session.add(quote)
    await session.commit()
    await session.refresh(quote)
    return quote


async def test_a_cc_by_photo_puts_its_credit_on_the_card(session, author, tmp_path, monkeypatch, spy):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    quote = await _quote_with_photo(
        session, author, tmp_path, credit="Jane Doe", license="CC BY-SA 4.0"
    )
    await session.refresh(author, ["images"])

    await image_service.render_quote_card(session, quote=quote, force=True)

    assert spy[-1]["photo_credit"] == "Photo: Jane Doe, CC BY-SA 4.0"


@pytest.mark.parametrize(
    "fields",
    [{}, {"credit": "Jane Doe", "license": "CC0"}, {"credit": "Jane", "license": "Public domain"}],
)
async def test_an_upload_or_free_of_credit_photo_prints_nothing(
    session, author, tmp_path, monkeypatch, spy, fields
):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    quote = await _quote_with_photo(session, author, tmp_path, **fields)

    await image_service.render_quote_card(session, quote=quote, force=True)

    assert spy[-1]["photo_credit"] is None
