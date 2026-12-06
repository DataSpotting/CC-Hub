"""Platform credential management and the Settings page."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.config import settings
from hub.posting.database import get_db
from hub.posting.models import ApiCredential, AuthorImage
from hub.posting.redirects import see_other
from hub.posting.security import encrypt_secret, require_login
from hub.posting.services import settings_service, token_refresh
from hub.posting.services.platforms import registry
from hub.posting.templating import templates

logger = logging.getLogger(__name__)
router = APIRouter(tags=["credentials"])

#: Stand-ins for the Settings page's live theme preview -- it renders one
#: sample card, not a real quote, so nothing here needs to exist in the
#: database.
_PREVIEW_QUOTE = "The way to get started is to quit talking and begin doing."
_PREVIEW_AUTHOR = "Walt Disney"


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    saved: str | None = None,
    theme_saved: bool = False,
    theme_error: str | None = None,
    preset_saved: str | None = None,
    preset_deleted: bool = False,
    tags_saved: bool = False,
    tags_error: str | None = None,
    tokens_checked: str | None = None,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "platforms": await registry.credential_status(db),
            "tokens": await token_refresh.statuses(db),
            "planned": registry.PLANNED_PLATFORMS,
            "saved": saved,
            "card_theme": await settings_service.get_card_theme(db),
            "card_presets": await settings_service.list_card_presets(db),
            "quote_tags": await settings_service.get_quote_tags(db),
            "tags_saved": tags_saved,
            "tags_error": tags_error,
            "theme_saved": theme_saved,
            "theme_error": theme_error,
            "preset_saved": preset_saved,
            "preset_deleted": preset_deleted,
            "tokens_checked": tokens_checked,
        },
    )


@router.post("/settings/tokens/check")
async def check_tokens_now(_user: str = Depends(require_login)):
    """Ask Meta about every token now, rather than at the next daily pass."""
    outcomes = await token_refresh.check_tokens()
    words = {"ok": "fine", "invalid": "not working", "failed": "could not reach Meta"}
    summary = ", ".join(f"{name} {words.get(o, o)}" for name, o in sorted(outcomes.items()))
    return see_other("/settings", tokens_checked=summary or "nothing to check")


def _theme_from_form(form) -> settings_service.CardTheme:
    """The theme as submitted, validated. Raises ValueError for the form.

    The gradient fields fall back to their defaults when absent, so a form or
    a script that only sends the two duotone colours still works.
    """
    defaults = settings_service.CardTheme()
    try:
        strength = int(str(form.get("strength") or defaults.strength))
    except ValueError:
        raise ValueError("Gradient strength is a number from 0 to 100.") from None
    theme = settings_service.CardTheme(
        shadow_hex=(form.get("shadow_hex") or "").strip(),
        highlight_hex=(form.get("highlight_hex") or "").strip(),
        end_hex=(form.get("end_hex") or defaults.end_hex).strip(),
        direction=(form.get("direction") or defaults.direction).strip(),
        strength=strength,
    )
    theme.validate()
    return theme


@router.post("/settings/card-theme")
async def save_card_theme(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    try:
        theme = _theme_from_form(form)
    except ValueError as exc:
        return see_other("/settings", theme_error=str(exc))

    await settings_service.save_card_theme(db, theme)
    logger.info("Saved card theme")

    return see_other("/settings", theme_saved=True)


@router.post("/settings/quote-tags")
async def save_quote_tags(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    submitted = settings_service.QuoteTags(
        enabled=form.get("enabled") == "on",
        hashtags=settings_service.parse_hashtag_list(str(form.get("hashtags") or "")),
        include_label=form.get("include_label") == "on",
        threads_topic=str(form.get("threads_topic") or ""),
    )
    try:
        await settings_service.save_quote_tags(db, submitted)
    except settings_service.TagsError as exc:
        return see_other("/settings", tags_error=str(exc))
    return see_other("/settings", tags_saved=True)


@router.post("/settings/card-theme/presets")
async def save_card_preset(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    try:
        preset = await settings_service.save_card_preset(
            db,
            str(form.get("preset_name") or ""),
            str(form.get("shadow_hex") or "").strip(),
            str(form.get("highlight_hex") or "").strip(),
        )
    except settings_service.PresetError as exc:
        return see_other("/settings", theme_error=str(exc))
    return see_other("/settings", preset_saved=preset.name)


@router.post("/settings/card-theme/presets/delete")
async def delete_card_preset(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    form = await request.form()
    try:
        await settings_service.delete_card_preset(db, str(form.get("preset_name") or ""))
    except settings_service.PresetError as exc:
        return see_other("/settings", theme_error=str(exc))
    return see_other("/settings", preset_deleted=True)


@router.post("/api/settings/card-theme/preview")
async def preview_card_theme(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Render one sample card in the colors currently typed in, unsaved.

    Overwrites a fixed filename rather than one keyed by the colors -- this
    is a scratch preview, not a card that needs to survive for anyone else
    to see, and a fixed name means nothing here ever needs pruning.
    """
    from hub.posting.services import image_service

    form = await request.form()
    try:
        theme = _theme_from_form(form)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    sample = (
        await db.execute(select(AuthorImage).order_by(AuthorImage.id).limit(1))
    ).scalar_one_or_none()
    background = None
    if sample is not None and Path(sample.image_path).is_file():
        background = sample.image_path

    settings.ensure_media_dirs()
    output_path = settings.generated_dir / "theme-preview.jpg"

    try:
        await asyncio.to_thread(
            image_service.render_card_sync,
            quote_text=_PREVIEW_QUOTE,
            author_name=_PREVIEW_AUTHOR,
            background_path=background,
            output_path=output_path,
            preset="square",
            tint_shadow=theme.shadow_rgb,
            tint_highlight=theme.highlight_rgb,
            style=theme.style_defaults(),
        )
    except Exception as exc:
        logger.exception("Card theme preview render failed")
        return JSONResponse({"error": str(exc)}, status_code=500)

    return JSONResponse({"ok": True, "url": f"/media/generated/{output_path.name}"})


@router.post("/settings/{platform}")
async def save_credentials(
    platform: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Save one platform's credentials.

    A blank secret field means "leave the stored value alone", so the form can
    be resubmitted to change a handle without retyping the password.
    """
    try:
        fields = registry.credential_fields(platform)
    except ValueError:
        return JSONResponse({"error": "Unknown platform"}, status_code=404)

    form = await request.form()

    row = (
        await db.execute(
            select(ApiCredential).where(ApiCredential.platform == platform)
        )
    ).scalar_one_or_none()

    if row is None:
        row = ApiCredential(platform=platform, other_config={})
        db.add(row)

    other_config = dict(row.other_config or {})
    secret_columns = registry.secret_column_map(platform)

    for field in fields:
        submitted = (form.get(field.key) or "").strip()

        if field.secret:
            if not submitted:
                continue  # blank means unchanged
            column = secret_columns[field.key]
            setattr(row, column, encrypt_secret(submitted))
            # A new token has its own age; the old one's renewal history and
            # any recorded failure no longer describe it.
            for key in token_refresh.BOOKKEEPING:
                other_config.pop(key, None)
        else:
            other_config[field.key] = submitted

    row.other_config = other_config
    row.is_active = True

    await db.commit()
    logger.info("Saved credentials for %s", platform)

    return see_other("/settings", saved=platform)


@router.post("/api/credentials/{platform}/test")
async def test_connection(
    platform: str,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    """Verify stored credentials against the live platform.

    Deliberately bypasses the dry-run substitution: the point of this button is
    to reach the real service.
    """
    try:
        cls = registry.adapter_class(platform)
    except ValueError:
        return JSONResponse({"ok": False, "detail": "Unknown platform"}, status_code=404)

    credentials = await registry.load_credentials(db, platform)
    adapter = cls(credentials)

    if not adapter.has_credentials():
        return JSONResponse(
            {
                "ok": False,
                "detail": f"No credentials saved for {cls.display_name} yet.",
            }
        )

    try:
        result = await adapter.verify()
    except Exception as exc:
        logger.exception("Connection test for %s raised", platform)
        return JSONResponse({"ok": False, "detail": f"{type(exc).__name__}: {exc}"})

    return JSONResponse(
        {"ok": result.ok, "detail": result.detail, "account": result.account}
    )


@router.post("/settings/{platform}/delete")
async def delete_credentials(
    platform: str,
    db: AsyncSession = Depends(get_db),
    _user: str = Depends(require_login),
):
    row = (
        await db.execute(
            select(ApiCredential).where(ApiCredential.platform == platform)
        )
    ).scalar_one_or_none()

    if row is not None:
        await db.delete(row)
        await db.commit()
        logger.info("Deleted credentials for %s", platform)

    return see_other("/settings")
