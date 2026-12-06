"""Reads the curator's /api/export/*. Read-only: nothing here writes there. The same shape as
``posting_client``: a bearer token of its own, pages of ``items`` / ``next_after_id`` / ``more``."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from .config import Settings


class CuratorError(Exception):
    """The curator could not be read; the next run tries again."""


class CuratorClient:
    PAGE = 200

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not settings.curator_api_token:
            raise CuratorError("CURATOR_API_TOKEN is not set, so there is nothing to pull with.")
        self._http = httpx.AsyncClient(
            base_url=settings.curator_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.curator_api_token}"},
            timeout=settings.curator_timeout_seconds,
            transport=transport,
        )

    async def __aenter__(self) -> CuratorClient:
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise CuratorError(f"{path}: {exc.__class__.__name__}: {exc}") from exc
        if response.status_code != 200:
            # 401: a wrong token; 503: the curator has no METRICS_API_TOKEN; 403: an older curator
            # without the export refusing the Docker name as a host.
            raise CuratorError(f"{path}: HTTP {response.status_code}: {response.text[:200]}")
        try:
            return response.json()
        except ValueError as exc:
            raise CuratorError(f"{path}: answer was not JSON") from exc

    async def ping(self) -> None:
        await self._get("/api/export/ping", {})

    async def pages(self, stream: str, *, after_id: int = 0) -> AsyncIterator[dict[str, Any]]:
        while True:
            page = await self._get(f"/api/export/{stream}", {"after_id": after_id, "limit": self.PAGE})
            yield page
            if not page.get("more"):
                return
            if page["next_after_id"] <= after_id:  # would loop forever
                raise CuratorError(f"/api/export/{stream}: cursor did not advance past {after_id}")
            after_id = page["next_after_id"]
