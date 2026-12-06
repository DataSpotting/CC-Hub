"""A quote card from the operator's own photo: rendering."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageStat

from hub.posting.services.image_service import (
    PRESETS,
    ImageRenderError,
    normalise_card_options,
    render_card_sync,
    render_custom_card_sync,
)

OPTIONS = {
    "text": "The only way to do great work is to love what you do.",
    "attribution": "Steve Jobs",
    "layout": "overlay",
    "shape": "square",
    "duotone": False,
    "shadow": "#0a081e",
    "highlight": "#96b9eb",
    "darkness": 2,
    "position": "center",
}


def _photo(path: Path, colour=(200, 40, 40), size=(1200, 800)) -> Path:
    Image.new("RGB", size, colour).save(path, "JPEG")
    return path


def _render(tmp_path, photo, name="out.jpg", **overrides) -> tuple[Image.Image, object]:
    out = tmp_path / name
    result = render_custom_card_sync(photo, {**OPTIONS, **overrides}, out)
    with Image.open(out) as image:
        return image.convert("RGB").copy(), result


def _mean(image: Image.Image, box=None) -> tuple[float, float, float]:
    return tuple(ImageStat.Stat(image.crop(box) if box else image).mean)  # type: ignore[return-value]


# --- options ---


def test_options_are_whitelisted_and_clamped():
    opts = normalise_card_options(
        {"text": "x" * 900, "attribution": "y" * 500, "layout": "diagonal",
         "shape": "../../etc", "darkness": "99", "position": "sideways",
         "shadow": "nope", "highlight": "#123456", "duotone": "on", "add_hashtags": "1"}
    )
    assert len(opts["text"]) == 600 and len(opts["attribution"]) == 120
    assert opts["layout"] == "overlay" and opts["shape"] in PRESETS
    assert opts["darkness"] == 3 and opts["position"] == "center"
    assert opts["highlight"] == "#123456" and opts["shadow"] != "nope"
    assert opts["duotone"] is True and opts["add_hashtags"] is True


def test_junk_options_heal_but_a_submitted_form_is_strict():
    assert normalise_card_options(None)["layout"] == "overlay"
    assert normalise_card_options({"darkness": "lots"})["darkness"] == 2

    with pytest.raises(ValueError, match="Type the quote"):
        normalise_card_options({"text": "  "}, strict=True)
    with pytest.raises(ValueError, match="over 600"):
        normalise_card_options({"text": "x" * 601, "layout": "overlay"}, strict=True)
    with pytest.raises(ValueError, match="not a colour"):
        normalise_card_options({"text": "hi", "layout": "overlay", "shadow": "red"}, strict=True)
    with pytest.raises(ValueError, match="Choose a layout"):
        normalise_card_options({"text": "hi", "layout": "wat"}, strict=True)


def test_line_breaks_in_the_quote_are_kept():
    assert normalise_card_options({"text": "one\r\ntwo"})["text"] == "one\ntwo"


# --- overlay ---


@pytest.mark.parametrize("shape", sorted(PRESETS))
@pytest.mark.parametrize("layout", ["overlay", "split"])
def test_both_layouts_fill_the_chosen_canvas(tmp_path, shape, layout):
    image, result = _render(tmp_path, _photo(tmp_path / "p.jpg"), shape=shape, layout=layout)
    assert image.size == PRESETS[shape] and result.fits


def test_duotone_recolours_the_photo_and_off_keeps_its_colour(tmp_path):
    red = _photo(tmp_path / "red.jpg", (220, 30, 30))
    plain, _ = _render(tmp_path, red, "a.jpg", duotone=False, darkness=0)
    duo, _ = _render(tmp_path, red, "b.jpg", duotone=True, darkness=0)

    corner = (5, 5, 60, 60)  # away from the text
    r, g, b = _mean(plain, corner)
    assert r > 150 and r > b * 2, "colour mode should stay red"
    r, g, b = _mean(duo, corner)
    assert b > r, "duotone should map to the blue-ish highlight/shadow pair"


def test_darkening_lowers_brightness_but_not_at_zero(tmp_path):
    bright = _photo(tmp_path / "w.jpg", (235, 235, 235))
    zero, _ = _render(tmp_path, bright, "z.jpg", darkness=0)
    strong, _ = _render(tmp_path, bright, "s.jpg", darkness=3)
    corner = (5, 5, 60, 60)
    assert _mean(zero, corner)[0] > 225
    assert _mean(strong, corner)[0] < _mean(zero, corner)[0] * 0.5


def test_text_stays_readable_on_a_bright_photo(tmp_path):
    """With a tint, the words (white) must stand clear of the background."""
    bright = _photo(tmp_path / "w.jpg", (240, 240, 240))
    image, _ = _render(tmp_path, bright, darkness=3)
    lightest = max(ImageStat.Stat(image.crop((100, 300, 980, 700)).convert("L")).extrema[0][1], 0)
    background = ImageStat.Stat(image.crop((5, 5, 60, 60)).convert("L")).mean[0]
    assert lightest > 240 and background < 120


def test_position_moves_the_text(tmp_path):
    photo = _photo(tmp_path / "p.jpg", (30, 30, 30))
    top, _ = _render(tmp_path, photo, "t.jpg", position="top", darkness=0)
    bottom, _ = _render(tmp_path, photo, "b.jpg", position="bottom", darkness=0)

    def ink_rows(image):
        rows = [
            y for y in range(image.height)
            if ImageStat.Stat(image.crop((0, y, image.width, y + 1)).convert("L")).extrema[0][1] > 200
        ]
        return min(rows), max(rows)

    t_first, _ = ink_rows(top)
    b_first, b_last = ink_rows(bottom)
    assert t_first < 200 < 500 < b_first  # the top block starts high, the bottom one low
    assert b_last > top.height - 200


def test_a_phone_photo_is_rotated_upright(tmp_path):
    """Stored sideways with an EXIF flag: the card must show it the right way up."""
    path = tmp_path / "phone.jpg"
    photo = Image.new("RGB", (900, 600), (0, 0, 0))
    photo.paste((255, 255, 255), (0, 0, 450, 600))  # left half white, right half black
    exif = photo.getexif()
    exif[0x0112] = 6  # display rotated 90 degrees clockwise: left half ends up on top
    photo.save(path, "JPEG", exif=exif)

    image, _ = _render(tmp_path, path, darkness=0, text="x", attribution="")
    assert _mean(image, (0, 0, 1080, 300))[0] > _mean(image, (0, 780, 1080, 1080))[0] + 100


def test_the_photo_is_cropped_to_fill_not_stretched(tmp_path):
    wide = tmp_path / "wide.jpg"
    photo = Image.new("RGB", (2000, 500), (0, 0, 0))
    photo.paste((255, 255, 255), (900, 0, 1100, 500))  # a centre stripe survives a centre crop
    photo.save(wide, "JPEG")
    image, _ = _render(tmp_path, wide, darkness=0, text="x", attribution="")
    assert _mean(image, (500, 5, 580, 60))[0] > 200


def test_an_unreadable_photo_is_refused_not_replaced(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image")
    for layout in ("overlay", "split"):
        with pytest.raises(ImageRenderError):
            render_custom_card_sync(bad, {**OPTIONS, "layout": layout}, tmp_path / "x.jpg")
        assert not (tmp_path / "x.jpg").exists()


def test_an_enormous_photo_is_refused(tmp_path, monkeypatch):
    from hub.posting.services import image_service

    monkeypatch.setattr(image_service, "MAX_SOURCE_PIXELS", 1000)
    with pytest.raises(ImageRenderError, match="megapixels"):
        render_custom_card_sync(_photo(tmp_path / "p.jpg"), OPTIONS, tmp_path / "x.jpg")


def test_text_that_cannot_fit_reports_it(tmp_path):
    photo = _photo(tmp_path / "p.jpg")
    # One unbreakable word wider than the card cannot be wrapped, whatever the
    # font size; the height check alone would call this a fit.
    jammed = "x" * 400
    for layout in ("overlay", "split"):
        _, result = _render(tmp_path, photo, layout=layout, text=jammed)
        assert result.fits is False, layout


def test_the_longest_allowed_quote_of_ordinary_words_still_fits(tmp_path):
    photo = _photo(tmp_path / "p.jpg")
    words = ("word " * 130).strip()
    for layout in ("overlay", "split"):
        _, result = _render(tmp_path, photo, layout=layout, text=words)
        assert result.fits is True, layout
    _, short = _render(tmp_path, photo, "s.jpg", layout="split", text="Short.")
    assert short.fits is True


def test_the_same_inputs_give_the_same_bytes(tmp_path):
    photo = _photo(tmp_path / "p.jpg")
    for layout in ("overlay", "split"):
        render_custom_card_sync(photo, {**OPTIONS, "layout": layout}, tmp_path / "a.jpg")
        render_custom_card_sync(photo, {**OPTIONS, "layout": layout}, tmp_path / "b.jpg")
        assert (tmp_path / "a.jpg").read_bytes() == (tmp_path / "b.jpg").read_bytes()


# --- split reuses the existing card, and leaves it untouched by default ---


def test_split_without_duotone_keeps_the_photos_colour(tmp_path):
    red = _photo(tmp_path / "red.jpg", (220, 30, 30), size=(900, 1100))
    plain, _ = _render(tmp_path, red, "a.jpg", layout="split", shape="portrait", duotone=False)
    duo, _ = _render(tmp_path, red, "b.jpg", layout="split", shape="portrait", duotone=True)
    area = (150, 300, 400, 800)  # inside the photo half, clear of the feathered edges
    assert _mean(plain, area)[0] > _mean(plain, area)[2] * 2
    assert _mean(duo, area)[2] > _mean(duo, area)[0]


def test_the_existing_card_render_is_unchanged_by_the_new_parameters(tmp_path):
    photo = _photo(tmp_path / "p.jpg")
    kwargs = dict(quote_text="Same as ever.", author_name="Someone", background_path=photo)
    render_card_sync(output_path=tmp_path / "old.jpg", **kwargs)
    render_card_sync(output_path=tmp_path / "new.jpg", duotone=True, upright=False, **kwargs)
    assert (tmp_path / "old.jpg").read_bytes() == (tmp_path / "new.jpg").read_bytes()
    with Image.open(tmp_path / "old.jpg") as a, Image.open(tmp_path / "new.jpg") as b:
        assert ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None
