"""Configurable card tint colors: hex parsing, settings storage, rendering."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image

from hub.posting.services import image_service, settings_service
from hub.posting.services.image_service import (
    PRESETS,
    hex_to_rgb,
    render_card_sync,
    rgb_to_hex,
)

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
    from hub.posting.models import AppSetting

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


# --- Presets ---


async def test_the_three_built_in_presets_are_always_listed(session):
    presets = await settings_service.list_card_presets(session)
    names = [p.name for p in presets]
    assert names[:3] == ["Blue", "Black & White", "Earth tone"]
    assert all(p.builtin for p in presets[:3])
    # Blue is exactly what cards rendered in before themes were configurable.
    assert presets[0].shadow_hex == settings_service.CardTheme().shadow_hex
    assert presets[0].highlight_hex == settings_service.CardTheme().highlight_hex


async def test_a_custom_preset_saves_replaces_and_deletes(session):
    await settings_service.save_card_preset(session, "  Sunset ", "#101010", "#FFAA00")
    listed = await settings_service.list_card_presets(session)
    assert [p.name for p in listed if not p.builtin] == ["Sunset"]
    assert listed[-1].highlight_hex == "#ffaa00"  # stored canonically

    await settings_service.save_card_preset(session, "sunset", "#000000", "#ffffff")
    custom = [p for p in await settings_service.list_card_presets(session) if not p.builtin]
    assert len(custom) == 1 and custom[0].shadow_hex == "#000000"

    assert await settings_service.delete_card_preset(session, custom[0].name) is True
    assert await settings_service.delete_card_preset(session, "Sunset") is False
    assert [p for p in await settings_service.list_card_presets(session) if not p.builtin] == []


@pytest.mark.parametrize(
    ("name", "shadow", "highlight"),
    [
        ("", "#000000", "#ffffff"),
        ("x" * 41, "#000000", "#ffffff"),
        ("blue", "#000000", "#ffffff"),  # clashes with a built-in, any case
        ("Fine", "nope", "#ffffff"),
    ],
)
async def test_bad_presets_are_refused(session, name, shadow, highlight):
    with pytest.raises(settings_service.PresetError):
        await settings_service.save_card_preset(session, name, shadow, highlight)


async def test_built_in_presets_cannot_be_deleted(session):
    with pytest.raises(settings_service.PresetError):
        await settings_service.delete_card_preset(session, "Blue")


async def test_a_hand_edited_preset_row_is_skipped_not_fatal(session):
    await settings_service._write(
        session,
        settings_service.CARD_PRESETS_KEY,
        {"presets": [{"name": "Bad", "shadow_hex": "zzz", "highlight_hex": "#fff000"}, "junk"]},
    )
    listed = await settings_service.list_card_presets(session)
    assert [p.name for p in listed] == ["Blue", "Black & White", "Earth tone"]


async def test_the_preset_routes_and_settings_page(client, session):
    response = await client.post(
        "/settings/card-theme/presets",
        data={"preset_name": "Mine <b>", "shadow_hex": "#111111", "highlight_hex": "#eeeeee"},
    )
    assert response.status_code == 303 and "preset_saved" in response.headers["location"]

    page = await client.get("/settings")
    assert "Black &amp; White" in page.text
    assert "Mine &lt;b&gt;" in page.text  # autoescaped, never raw
    assert "Mine <b>" not in page.text

    bad = await client.post(
        "/settings/card-theme/presets",
        data={"preset_name": "Blue", "shadow_hex": "#111111", "highlight_hex": "#eeeeee"},
    )
    assert "theme_error" in bad.headers["location"]

    gone = await client.post("/settings/card-theme/presets/delete", data={"preset_name": "Mine <b>"})
    assert "preset_deleted" in gone.headers["location"]
    await session.rollback()
    assert [p for p in await settings_service.list_card_presets(session) if not p.builtin] == []
