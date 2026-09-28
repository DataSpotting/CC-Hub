"""Configurable card tint colors: hex parsing, settings storage, rendering."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image

from services import image_service, settings_service
from services.image_service import PRESETS, hex_to_rgb, render_card_sync, rgb_to_hex

# --- hex <-> rgb ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("#0a081e", (10, 8, 30)),
        ("0a081e", (10, 8, 30)),
        ("#FFFFFF", (255, 255, 255)),
        ("#000000", (0, 0, 0)),
    ],
)
def test_hex_to_rgb_parses_with_or_without_the_hash(value, expected):
    assert hex_to_rgb(value) == expected


@pytest.mark.parametrize("bad", ["", "not a color", "#fff", "#gggggg", "#0a081e12"])
def test_hex_to_rgb_rejects_anything_not_six_hex_digits(bad):
    with pytest.raises(ValueError):
        hex_to_rgb(bad)


def test_rgb_to_hex_round_trips():
    assert rgb_to_hex(hex_to_rgb("#96b9eb")) == "#96b9eb"


# --- settings_service.CardTheme ---


async def test_get_card_theme_defaults_when_nothing_is_saved(session):
    theme = await settings_service.get_card_theme(session)
    assert theme.shadow_rgb == image_service.PHOTO_TINT_SHADOW
    assert theme.highlight_rgb == image_service.PHOTO_TINT_HIGHLIGHT


async def test_card_theme_round_trips_through_save(session):
    theme = settings_service.CardTheme(shadow_hex="#111111", highlight_hex="#eeeeee")
    await settings_service.save_card_theme(session, theme)

    reloaded = await settings_service.get_card_theme(session)
    assert reloaded.shadow_hex == "#111111"
    assert reloaded.highlight_hex == "#eeeeee"
    assert reloaded.shadow_rgb == (17, 17, 17)


async def test_an_unparseable_stored_color_heals_to_the_default(session):
    from app.models import AppSetting

    session.add(
        AppSetting(
            key=settings_service.CARD_THEME_KEY,
            value={"shadow_hex": "not a color", "highlight_hex": "#eeeeee"},
        )
    )
    await session.commit()

    theme = await settings_service.get_card_theme(session)
    assert theme.shadow_hex == rgb_to_hex(image_service.PHOTO_TINT_SHADOW)
    assert theme.highlight_hex == "#eeeeee"


# --- render_card_sync tint overrides ---


def test_render_card_sync_uses_the_given_tint_for_the_gradient(tmp_path):
    out = tmp_path / "card.jpg"
    highlight = (255, 0, 0)
    render_card_sync(
        quote_text="Short.",
        author_name="Someone",
        background_path=None,
        output_path=out,
        preset="square",
        tint_shadow=(0, 0, 0),
        tint_highlight=highlight,
    )
    img = Image.open(out).convert("RGB")
    pixel = img.getpixel((2, 2))
    # No photo, so the far-left pixel is the gradient's own highlight end.
    # JPEG is lossy -- allow a little quantisation noise.
    assert all(abs(a - b) < 15 for a, b in zip(pixel, highlight, strict=True))


def test_render_card_sync_tints_the_photo_with_the_given_colors(tmp_path):
    photo = tmp_path / "author.jpg"
    Image.new("RGB", (400, 400), (128, 128, 128)).save(photo)

    out = tmp_path / "card.jpg"
    highlight = (10, 200, 10)
    render = render_card_sync(
        quote_text="Short.",
        author_name="Someone",
        background_path=photo,
        output_path=out,
        preset="square",
        tint_shadow=(0, 0, 0),
        tint_highlight=highlight,
    )
    assert render.background_used

    width, height = PRESETS["square"]
    img = Image.open(out).convert("RGB")
    # Centre of the photo box -- well clear of the feathered edges -- should
    # read close to the mid-grey source mapped through the given highlight.
    pixel = img.getpixel((width // 4, height // 2))
    # A mid-grey source colorized between black and `highlight` lands near
    # highlight / 2. Generous tolerance: this is a sanity check on hue, not
    # an exact colorimetry assertion.
    assert pixel[1] > pixel[0] and pixel[1] > pixel[2], (
        f"expected a green-dominant tint from {highlight}, got {pixel}"
    )


# --- HTTP: Settings page save + preview ---


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )

    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_saving_the_theme_form_persists_it(client, session):
    response = await client.post(
        "/settings/card-theme",
        data={"shadow_hex": "#123456", "highlight_hex": "#abcdef"},
    )
    assert response.status_code == 303
    assert "theme_saved" in response.headers["location"]

    await session.rollback()
    theme = await settings_service.get_card_theme(session)
    assert theme.shadow_hex == "#123456"
    assert theme.highlight_hex == "#abcdef"


async def test_saving_an_invalid_hex_value_is_rejected(client, session):
    response = await client.post(
        "/settings/card-theme",
        data={"shadow_hex": "not-a-color", "highlight_hex": "#abcdef"},
    )
    assert response.status_code == 303
    assert "theme_error" in response.headers["location"]

    await session.rollback()
    theme = await settings_service.get_card_theme(session)
    assert theme.shadow_hex != "not-a-color"


async def test_the_preview_endpoint_renders_a_sample_card(client, tmp_path, monkeypatch):
    monkeypatch.setattr(image_service.settings, "media_root", tmp_path)

    response = await client.post(
        "/api/settings/card-theme/preview",
        data={"shadow_hex": "#000000", "highlight_hex": "#ffffff"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["url"] == "/media/generated/theme-preview.jpg"
    assert (tmp_path / "generated" / "theme-preview.jpg").is_file()


async def test_the_preview_endpoint_rejects_bad_hex(client):
    response = await client.post(
        "/api/settings/card-theme/preview",
        data={"shadow_hex": "nope", "highlight_hex": "#ffffff"},
    )
    assert response.status_code == 400
    assert "error" in response.json()
