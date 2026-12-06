"""Reads the curator's page of posts with their story's context, in the process
(``hub/curator/export.py``). Read-only. The same shape as ``posting_client``: pages of ``items`` /
``next_after_id`` / ``more``; until the hub's phase 4 it was HTTP with a token of its own."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol


class CuratorError(Exception):
    """The curator's tables could not be read; the next run tries again."""


class Source(Protocol):
    async def page(self, stream: str, *, after_id: int, limit: int) -> dict[str, Any]: ...


class LocalCurator:
    """The curator in this process, each page in a curator session of its own."""

    async def page(self, stream: str, *, after_id: int, limit: int) -> dict[str, Any]:
        from hub.curator import database, export

        if stream != "posts":
            raise ValueError(f"The curator has no stream {stream!r}.")
        async with database.sessionmaker()() as db:
            return await export.posts_page(db, after_id=after_id, limit=limit)


class CuratorClient:
    PAGE = 200

    def __init__(self, *, source: Source | None = None) -> None:
        self._source = source or LocalCurator()

    async def __aenter__(self) -> CuratorClient:
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def pages(self, stream: str, *, after_id: int = 0) -> AsyncIterator[dict[str, Any]]:
        while True:
            try:
                page = await self._source.page(stream, after_id=after_id, limit=self.PAGE)
            except Exception as exc:
                raise CuratorError(f"{stream}: {exc.__class__.__name__}: {exc}") from exc
            yield page
            if not page.get("more"):
                return
            if page["next_after_id"] <= after_id:  # would loop forever
                raise CuratorError(f"{stream}: cursor did not advance past {after_id}")
            after_id = page["next_after_id"]
