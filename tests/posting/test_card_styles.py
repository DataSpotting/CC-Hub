"""Card styles: layouts, the text grid, crop position, gradients and negative.

Rendering is measured, not eyeballed: the words are the only near-white pixels
on these cards (the photos are dark or saturated, and the gradient's brightest
colour has no channel over 235), so where the white ink lands says where the
text went.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageStat
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import AuthorImage, ScheduledPost
from hub.posting.services import automation_service, image_service, settings_service
from hub.posting.services.image_service import (
    DEFAULT_CARD_STYLE,
    _gradient,
    normalise_card_style,
    render_card_sync,
)


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


def _photo(path: Path, colour=(30, 30, 30), size=(1200, 800)) -> Path:
    Image.new("RGB", size, colour).save(path, "PNG")
    return path


def _two_tone(path: Path, *, vertical=False, size=(2000, 1000)) -> Path:
    """White on one side (left, or top), black on the other."""
    image = Image.new("RGB", size, (0, 0, 0))
    half = (size[0] // 2, size[1]) if not vertical else (size[0], size[1] // 2)
    image.paste((255, 255, 255), (0, 0, *half))
    image.save(path, "PNG")
    return path


def _card(tmp_path, name="card.jpg", *, photo=None, style=None, text="Short words.", **kw):
    out = tmp_path / name
    render = render_card_sync(
        quote_text=text,
        author_name="Someone",
        background_path=photo,
        output_path=out,
        style=style,
        duotone=kw.pop("duotone", False),
        **kw,
    )
    with Image.open(out) as image:
        return image.convert("RGB").copy(), render


def _ink(image: Image.Image) -> list[tuple[int, int]]:
    """Where the white text is."""
    width = image.width
    return [
        (i % width, i // width)
        for i, pixel in enumerate(image.getdata())
        if min(pixel) > 240
    ]


def _centroid(points):
    xs, ys = zip(*points, strict=True)
    return sum(xs) / len(xs), sum(ys) / len(ys)


def _mean(image: Image.Image, box=None):
    return tuple(ImageStat.Stat(image.crop(box) if box else image).mean)


# --- the style normaliser ---


def test_no_style_is_the_original_card():
    assert normalise_card_style(None) == DEFAULT_CARD_STYLE
    assert DEFAULT_CARD_STYLE["layout"] == "split_left"
    assert DEFAULT_CARD_STYLE["text_cell"] == "auto"
    assert DEFAULT_CARD_STYLE["negative"] is False
    assert DEFAULT_CARD_STYLE["focus_x"] is None and DEFAULT_CARD_STYLE["direction"] is None


def test_a_stored_style_heals_and_the_old_split_name_still_reads():
    style = normalise_card_style(
        {"layout": "split", "text_cell": "9,9", "focus_x": "250", "focus_y": "-4",
         "direction": "sideways", "strength": "abc", "end": "red", "darkness": "7",
         "text_width": "huge", "negative": "on"}
    )
    assert style["layout"] == "split_left"
    assert style["text_cell"] == "auto"
    assert (style["focus_x"], style["focus_y"]) == (100, 0)
    assert style["direction"] is None and style["strength"] is None and style["end"] is None
    assert style["darkness"] == 3 and style["text_width"] == "wide"
    assert style["negative"] is True


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"layout": "diagonal"}, "Choose a layout"),
        ({"text_cell": "5,0"}, "square on the text grid"),
        ({"text_cell": "left"}, "square on the text grid"),
        ({"direction": "up"}, "gradient direction"),
        ({"strength": "lots"}, "strength"),
        ({"end": "#12"}, "not a colour"),
        ({"focus_x": "middle"}, "crop position"),
    ],
)
def test_a_submitted_style_is_strict(raw, message):
    with pytest.raises(ValueError, match=message):
        normalise_card_style(raw, strict=True)


def test_a_good_style_passes_strict():
    style = normalise_card_style(
        {"layout": "whole", "text_cell": "0,4", "focus_x": "20", "focus_y": "80",
         "direction": "radial", "strength": "40", "end": "#AABBCC"},
        strict=True,
    )
    assert style["text_cell"] == "0,4" and style["end"] == "#aabbcc"
    assert (style["focus_x"], style["focus_y"], style["strength"]) == (20, 80, 40)


# --- gradients ---


def test_gradient_directions_start_and_end_where_they_say():
    start, end = (200, 100, 0), (0, 0, 100)
    lr = _gradient(100, 60, start, end, "lr")
    assert lr.getpixel((0, 30)) == start and lr.getpixel((99, 30)) == end
    rl = _gradient(100, 60, start, end, "rl")
    assert rl.getpixel((0, 30)) == end and rl.getpixel((99, 30)) == start
    tb = _gradient(100, 60, start, end, "tb")
    assert tb.getpixel((50, 0)) == start and tb.getpixel((50, 59)) == end
    bt = _gradient(100, 60, start, end, "bt")
    assert bt.getpixel((50, 0)) == end and bt.getpixel((50, 59)) == start


@pytest.mark.parametrize(
    ("direction", "start_at", "end_at"),
    [
        ("diag_down", (0, 0), (199, 199)),
        ("diag_up", (0, 199), (199, 0)),
        ("radial", (100, 100), (0, 0)),
    ],
)
def test_diagonal_and_radial_gradients(direction, start_at, end_at):
    start, end = (240, 240, 240), (0, 0, 0)
    image = _gradient(200, 200, start, end, direction)
    assert min(image.getpixel(start_at)) > 225
    assert max(image.getpixel(end_at)) < 20


def test_strength_zero_is_one_solid_colour_and_half_goes_half_way():
    solid = _gradient(80, 40, (100, 150, 200), (0, 0, 0), "lr", strength=0)
    assert solid.getcolors() == [(80 * 40, (100, 150, 200))]
    half = _gradient(80, 40, (100, 150, 200), (0, 0, 0), "lr", strength=50)
    assert half.getpixel((79, 0)) == (50, 75, 100)


def test_the_card_uses_the_gradient_end_and_strength(tmp_path):
    card, _ = _card(tmp_path, style={"end": "#ff0000", "direction": "lr"}, text="x")
    red = card.getpixel((card.width - 3, 3))
    assert red[0] > 200 and red[1] < 60
    flat, _ = _card(tmp_path, "flat.jpg", style={"strength": 0}, text="x")
    left, right = flat.getpixel((3, 3)), flat.getpixel((flat.width - 3, 3))
    assert all(abs(a - b) <= 3 for a, b in zip(left, right, strict=True))


# --- layouts ---


def test_no_style_renders_exactly_as_the_default_style(tmp_path):
    photo = _photo(tmp_path / "p.png")
    render_card_sync(quote_text="Same card.", author_name="A", background_path=photo,
                     output_path=tmp_path / "a.jpg")
    render_card_sync(quote_text="Same card.", author_name="A", background_path=photo,
                     output_path=tmp_path / "b.jpg", style=dict(DEFAULT_CARD_STYLE))
    assert (tmp_path / "a.jpg").read_bytes() == (tmp_path / "b.jpg").read_bytes()


@pytest.mark.parametrize(
    ("layout", "text_half"),
    [
        ("split_left", "right"),
        ("split_right", "left"),
        ("split_top", "bottom"),
        ("split_bottom", "top"),
    ],
)
def test_each_split_puts_the_words_in_their_own_half(tmp_path, layout, text_half):
    photo = _photo(tmp_path / "p.png")
    card, render = _card(tmp_path, photo=photo, style={"layout": layout},
                         text="A few words to find on the card.")
    assert render.background_used and render.fits
    ink = _ink(card)
    assert ink
    w, h = card.size
    inside = {
        "left": lambda x, y: x < w / 2,
        "right": lambda x, y: x >= w / 2,
        "top": lambda x, y: y < h / 2,
        "bottom": lambda x, y: y >= h / 2,
    }[text_half]
    assert sum(inside(x, y) for x, y in ink) / len(ink) > 0.98


def test_the_split_text_position_moves_the_words_within_their_half(tmp_path):
    photo = _photo(tmp_path / "p.png")
    top, _ = _card(tmp_path, "t.jpg", photo=photo, style={"position": "top"})
    bottom, _ = _card(tmp_path, "b.jpg", photo=photo, style={"position": "bottom"})
    assert _centroid(_ink(top))[1] < 400 < 680 < _centroid(_ink(bottom))[1]


@pytest.mark.parametrize("layout", ["overlay", "whole"])
def test_a_grid_cell_places_the_words(tmp_path, layout):
    photo = _photo(tmp_path / "p.png")
    style = {"layout": layout, "text_width": "narrow", "darkness": 0}
    corner, _ = _card(tmp_path, "c.jpg", photo=photo, style={**style, "text_cell": "0,0"})
    opposite, _ = _card(tmp_path, "o.jpg", photo=photo, style={**style, "text_cell": "4,4"})
    centre, _ = _card(tmp_path, "m.jpg", photo=photo, style={**style, "text_cell": "2,2"})

    cx, cy = _centroid(_ink(corner))
    ox, oy = _centroid(_ink(opposite))
    mx, my = _centroid(_ink(centre))
    assert cx < 400 and cy < 400
    assert ox > 680 and oy > 680
    assert 400 < mx < 680 and 400 < my < 680


def test_every_grid_cell_keeps_the_words_on_the_card(tmp_path):
    photo = _photo(tmp_path / "p.png")
    for cell in ("0,0", "1,3", "3,1", "4,4", "2,0", "0,2"):
        card, render = _card(tmp_path, f"{cell}.jpg", photo=photo,
                             style={"layout": "overlay", "text_cell": cell, "text_width": "medium"},
                             text="Words that should stay well inside the edges of the card.")
        assert render.fits
        xs = [x for x, _ in _ink(card)]
        ys = [y for _, y in _ink(card)]
        assert min(xs) > 20 and max(xs) < card.width - 20
        assert min(ys) > 20 and max(ys) < card.height - 20


def test_whole_keeps_the_entire_photo_and_the_gradient_fills_the_rest(tmp_path):
    wide = _photo(tmp_path / "wide.png", colour=(220, 20, 20), size=(2000, 1000))
    card, _ = _card(tmp_path, photo=wide, style={"layout": "whole", "darkness": 0}, text="x")
    # A 2:1 photo on a square card: a band across the middle, gradient above and below.
    middle = card.getpixel((540, 540))
    assert middle[0] > 180 and middle[1] < 70
    for y in (20, 1060):
        above = card.getpixel((540, y))
        assert not (above[0] > 180 and above[1] < 70)

    top, _ = _card(tmp_path, "top.jpg", photo=wide,
                   style={"layout": "whole", "darkness": 0, "focus_y": 0}, text="x")
    assert top.getpixel((540, 200))[0] > 180  # slid to the top of the card


def test_focus_moves_the_crop_window(tmp_path):
    photo = _two_tone(tmp_path / "lr.png")  # white left, black right
    style = {"layout": "overlay", "darkness": 0, "text_cell": "4,2"}
    left, _ = _card(tmp_path, "l.jpg", photo=photo, style={**style, "focus_x": 0}, text="x")
    right, _ = _card(tmp_path, "r.jpg", photo=photo, style={**style, "focus_x": 100}, text="x")
    top_band = (0, 0, 1080, 300)
    assert _mean(left, top_band)[0] > 200
    assert _mean(right, top_band)[0] < 50


def test_negative_inverts_the_photo_and_nothing_else(tmp_path):
    photo = _photo(tmp_path / "p.png", colour=(200, 40, 40))
    plain, _ = _card(tmp_path, "p.jpg", photo=photo, text="x")
    negative, _ = _card(tmp_path, "n.jpg", photo=photo, style={"negative": True}, text="x")

    inside_photo = (270, 540)  # middle of the left half, clear of the feather
    r, g, b = negative.getpixel(inside_photo)
    assert r < 80 and g > 180 and b > 180
    # The gradient behind the words is untouched.
    corner = (1075, 5)
    assert all(
        abs(a - c) <= 3
        for a, c in zip(plain.getpixel(corner), negative.getpixel(corner), strict=True)
    )


def test_negative_before_duotone_keeps_the_theme_colours(tmp_path):
    light = _photo(tmp_path / "light.png", colour=(250, 250, 250))
    shadow, highlight = (10, 8, 30), (150, 185, 235)
    card, _ = _card(tmp_path, photo=light, style={"negative": True}, text="x",
                    duotone=True, tint_shadow=shadow, tint_highlight=highlight)
    # A white photo, inverted, is black -- the duotone's shadow colour.
    assert all(abs(a - b) <= 8 for a, b in zip(card.getpixel((270, 540)), shadow, strict=True))


def test_the_photo_credit_follows_the_photo(tmp_path):
    photo = _photo(tmp_path / "p.png")
    card, _ = _card(tmp_path, photo=photo, style={"layout": "split_right"}, text="x",
                    photo_credit="Photo: Somebody, CC BY 4.0")
    ink = [(x, y) for x, y in _ink(card) if y > 1000]
    assert ink and min(x for x, _ in ink) > 540  # bottom-left of the right-hand photo


def test_a_custom_card_takes_every_layout(tmp_path):
    photo = _photo(tmp_path / "p.png", colour=(90, 60, 30))
    for layout in image_service.CARD_LAYOUTS:
        out = tmp_path / f"{layout}.jpg"
        render = image_service.render_custom_card_sync(
            photo, {"text": "Mine.", "layout": layout, "negative": True}, out
        )
        assert render.background_used and out.is_file()


# --- quote cards from the database ---


async def test_a_style_changes_the_cache_key_and_the_default_does_not(session, quotes):
    quote = quotes[0]
    plain = await image_service.render_quote_card(session, quote=quote)
    same = await image_service.render_quote_card(
        session, quote=quote, style=dict(DEFAULT_CARD_STYLE)
    )
    styled = await image_service.render_quote_card(
        session, quote=quote, style={"layout": "overlay"}
    )
    assert plain.path == same.path and plain.style is None
    assert styled.path != plain.path and styled.style["layout"] == "overlay"


async def test_a_photos_saved_focus_is_used_unless_the_post_sets_one(session, quotes):
    photo = _photo(settings.media_root / "face.png")
    image = AuthorImage(author_id=quotes[0].author_id, image_path=str(photo),
                        focus_x=10, focus_y=90)
    session.add(image)
    await session.commit()

    card = await image_service.render_quote_card(session, quote=quotes[0], style={"layout": "overlay"})
    assert (card.style["focus_x"], card.style["focus_y"]) == (10, 90)

    card = await image_service.render_quote_card(
        session, quote=quotes[0], style={"layout": "overlay", "focus_x": 60, "focus_y": 40}
    )
    assert (card.style["focus_x"], card.style["focus_y"]) == (60, 40)


async def test_the_theme_supplies_the_gradient_a_style_leaves_unset(session, quotes):
    await settings_service.save_card_theme(
        session, settings_service.CardTheme(end_hex="#ff0000", direction="radial", strength=60)
    )
    card = await image_service.render_quote_card(session, quote=quotes[0], style={"layout": "overlay"})
    assert card.style["end"] == "#ff0000" and card.style["direction"] == "radial"
    assert card.style["strength"] == 60

    card = await image_service.render_quote_card(
        session, quote=quotes[0], style={"layout": "overlay", "direction": "tb"}
    )
    assert card.style["direction"] == "tb"


async def test_a_quote_image_post_is_drawn_and_recorded_in_its_style(session, quotes):
    from hub.posting.services.content_builder import build_content
    from hub.posting.timeutils import utcnow

    post = ScheduledPost(
        source="manual", content_type="quote_image", quote_id=quotes[0].id,
        platforms={"bluesky": {}}, scheduled_time=utcnow(), status="processing",
        cooldown_days=0,
        options={"card_style": {"layout": "split_top", "negative": True}},
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)

    content, effects = await build_content(session, post)
    assert content.image_paths and content.image_paths[0].is_file()
    assert effects["card_extra"]["layout"] == "split_top"
    assert effects["card_extra"]["negative"] is True


# --- settings and automation ---


async def test_the_theme_heals_a_bad_stored_gradient(session):
    from hub.posting.models import AppSetting

    session.add(AppSetting(key=settings_service.CARD_THEME_KEY, value={
        "shadow_hex": "#000000", "highlight_hex": "#ffffff",
        "end_hex": "blue", "direction": "up", "strength": "most"}))
    await session.commit()
    theme = await settings_service.get_card_theme(session)
    defaults = settings_service.CardTheme()
    assert (theme.end_hex, theme.direction, theme.strength) == (
        defaults.end_hex, defaults.direction, defaults.strength)


async def test_automation_carries_its_card_style_into_the_series(session):
    config = settings_service.QuoteAutomation(
        content_type="quote_image",
        card_style={"layout": "whole", "text_cell": "1,1", "negative": "on"},
    )
    assert config.validate() == [] or all("platform" in p for p in config.validate())
    schedule = await automation_service.save(session, config)

    loaded = automation_service.config_of(schedule)
    assert loaded.card_style["layout"] == "whole" and loaded.card_style["text_cell"] == "1,1"
    options = automation_service._options_for(loaded)
    assert options["card_style"]["negative"] is True

    text_only = settings_service.QuoteAutomation(content_type="quote")
    assert "card_style" not in automation_service._options_for(text_only)


def test_automation_refuses_a_bad_style():
    config = settings_service.QuoteAutomation(card_style={"layout": "diagonal"})
    assert "Choose a layout." in config.validate()


async def test_an_old_automation_config_loads_with_the_default_style(session):
    from hub.posting.models import AppSetting

    session.add(AppSetting(key=settings_service.QUOTE_AUTOMATION_KEY,
                           value={"enabled": False, "slots": ["09:00"]}))
    await session.commit()
    config = await settings_service.get_quote_automation(session)
    assert config.card_style == DEFAULT_CARD_STYLE


# --- routes ---


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


STYLE_FORM = {
    "card_layout": "overlay",
    "card_position": "center",
    "card_text_cell": "4,0",
    "card_text_width": "medium",
    "card_darkness": "1",
    "card_adjust_crop": "on",
    "card_focus_x": "30",
    "card_focus_y": "70",
    "card_direction": "diag_up",
    "card_strength": "50",
    "card_own_end": "on",
    "card_end": "#223344",
    "card_negative": "on",
}


async def test_compose_saves_a_quote_cards_style(client, session, quotes):
    response = await client.post(
        "/compose",
        data={"content_type": "quote_image", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00", **STYLE_FORM},
    )
    assert response.status_code == 303 and "created" in response.headers["location"]

    await session.rollback()
    post = (await session.execute(select(ScheduledPost))).scalars().one()
    style = post.options["card_style"]
    assert style["layout"] == "overlay" and style["text_cell"] == "4,0"
    assert (style["focus_x"], style["focus_y"]) == (30, 70)
    assert style["end"] == "#223344" and style["negative"] is True


async def test_unticked_boxes_mean_inherit(client, session, quotes):
    form = {k: v for k, v in STYLE_FORM.items() if k not in ("card_adjust_crop", "card_own_end")}
    await client.post(
        "/compose",
        data={"content_type": "quote_image", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00", **form, "card_direction": ""},
    )
    await session.rollback()
    style = (await session.execute(select(ScheduledPost))).scalars().one().options["card_style"]
    assert style["focus_x"] is None and style["end"] is None and style["direction"] is None


async def test_compose_refuses_a_bad_style(client, session, quotes):
    response = await client.post(
        "/compose",
        data={"content_type": "quote_image", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00", **STYLE_FORM, "card_text_cell": "7,7"},
    )
    assert "error" in response.headers["location"]


async def test_the_quote_card_preview_draws_and_keeps_its_quote(client, quotes):
    response = await client.post("/api/cards/quote-preview", data={**STYLE_FORM})
    data = response.json()
    assert response.status_code == 200 and data["ok"]
    assert data["url"].startswith("/media/generated/quote-")
    first = data["quote_id"]

    again = (await client.post(
        "/api/cards/quote-preview", data={**STYLE_FORM, "quote_id": str(first)}
    )).json()
    assert again["quote_id"] == first


async def test_the_quote_card_preview_with_no_quotes_says_so(client, session):
    response = await client.post("/api/cards/quote-preview", data={})
    assert response.status_code == 404 and "no active quotes" in response.json()["error"]


async def test_a_custom_card_resolves_the_gradient_at_compose_time(client, session, tmp_path):
    photo = _photo(tmp_path / "mine.png")
    await settings_service.save_card_theme(
        session, settings_service.CardTheme(end_hex="#abcdef", direction="tb", strength=80)
    )
    response = await client.post(
        "/compose",
        data={"content_type": "custom_card", "platforms": "bluesky",
              "scheduled_time": "2099-01-01T09:00", "card_text": "Mine.",
              "card_layout": "whole", "card_text_cell": "0,0"},
        files=[("images", ("mine.png", photo.read_bytes(), "image/png"))],
    )
    assert response.status_code == 303 and "created" in response.headers["location"]
    await session.rollback()
    card = (await session.execute(select(ScheduledPost))).scalars().one().options["card"]
    assert card["layout"] == "whole" and card["text_cell"] == "0,0"
    assert (card["end"], card["direction"], card["strength"]) == ("#abcdef", "tb", 80)


async def test_settings_saves_the_gradient(client, session):
    response = await client.post(
        "/settings/card-theme",
        data={"shadow_hex": "#000000", "highlight_hex": "#ffffff",
              "end_hex": "#112233", "direction": "radial", "strength": "30"},
    )
    assert "theme_saved" in response.headers["location"]
    theme = await settings_service.get_card_theme(session)
    assert (theme.end_hex, theme.direction, theme.strength) == ("#112233", "radial", 30)

    bad = await client.post(
        "/settings/card-theme",
        data={"shadow_hex": "#000000", "highlight_hex": "#ffffff", "direction": "up"},
    )
    assert "theme_error" in bad.headers["location"]


async def test_an_author_photos_crop_is_saved_and_cleared(client, session, author):
    photo = _photo(settings.media_root / "face.png")
    image = AuthorImage(author_id=author.id, image_path=str(photo))
    session.add(image)
    await session.commit()
    image_id = image.id

    response = await client.post(
        f"/api/author-images/{image_id}/focus", data={"focus_x": "12", "focus_y": "140"}
    )
    assert response.json() == {"ok": True, "focus_x": 12, "focus_y": 100}
    await session.rollback()
    row = await session.get(AuthorImage, image_id, populate_existing=True)
    assert (row.focus_x, row.focus_y) == (12, 100)

    await client.post(f"/api/author-images/{image_id}/focus", data={"reset": "on"})
    await session.rollback()
    row = await session.get(AuthorImage, image_id, populate_existing=True)
    assert row.focus_x is None and row.focus_y is None

    bad = await client.post(f"/api/author-images/{image_id}/focus", data={"focus_x": "left"})
    assert bad.status_code == 400


async def test_the_pages_render_the_new_controls(client, author):
    compose = (await client.get("/compose")).text
    assert 'name="card_text_cell"' in compose and 'data-select-all="on"' in compose
    assert 'id="image-drop"' in compose and "/static/js/image_drop.js" in compose
    automation = (await client.get("/automation/new")).text
    assert 'name="card_layout"' in automation and 'data-select-all="on"' in automation
    settings_page = (await client.get("/settings")).text
    assert 'name="end_hex"' in settings_page and 'name="direction"' in settings_page
