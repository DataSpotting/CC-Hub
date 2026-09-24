"""Platform credential management and the Settings page."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import ApiCredential
from app.redirects import see_other
from app.security import encrypt_secret, require_login
from app.templating import templates
from services import token_refresh
from services.platforms import registry

logger = logging.getLogger(__name__)
router = APIRouter(tags=["credentials"])


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    saved: str | None = None,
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
        },
    )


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
