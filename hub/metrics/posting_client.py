"""Reads the posting app's /api/export/*. Read-only: nothing here writes there."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from .config import Settings


class PostingError(Exception):
    """The posting app could not be read; the next run tries again."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class PostingClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not settings.posting_api_token:
            raise PostingError("POSTING_API_TOKEN is not set, so there is nothing to pull with.")
        self.page_size = settings.posting_page_size
        self._http = httpx.AsyncClient(
            base_url=settings.posting_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.posting_api_token}"},
            timeout=settings.posting_timeout_seconds,
            transport=transport,
        )

    async def __aenter__(self) -> PostingClient:
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._http.get(path, params=params)
        except httpx.HTTPError as exc:
            raise PostingError(f"{path}: {exc.__class__.__name__}: {exc}") from exc
        if response.status_code != 200:
            # The body can name a wrong token (401) or an API that is off (503).
            raise PostingError(f"{path}: HTTP {response.status_code}: {response.text[:200]}", response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise PostingError(f"{path}: answer was not JSON") from exc

    async def ping(self) -> None:
        await self._get("/api/export/ping", {})

    async def pages(self, stream: str, *, after_id: int = 0, since: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """Pages of one stream ('posts', 'engagement' or 'followers') from after_id.

        Each page is the posting app's answer: items, next_after_id, more. The
        caller stores a page and its cursor together before asking for the next.
        """
        while True:
            params: dict[str, Any] = {"after_id": after_id, "limit": self.page_size}
            if since:
                params["since"] = since
            page = await self._get(f"/api/export/{stream}", params)
            yield page
            if not page.get("more"):
                return
            if page["next_after_id"] <= after_id:  # would loop forever
                raise PostingError(f"/api/export/{stream}: cursor did not advance past {after_id}")
            after_id = page["next_after_id"]
