"""Reads posting's pages of posts, readings, followers, comments and A/B tests, in the process
(``hub/posting/services/export.py``). Read-only: nothing here writes there.

Until the hub's phase 4 this was an HTTP client of posting's ``/api/export/*`` with a token of its
own (``METRICS_API_TOKEN``); the pages kept their shape, so the puller did not change.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol

from .config import Settings


class PostingError(Exception):
    """Posting's tables could not be read; the next run tries again."""


class Source(Protocol):
    async def page(self, stream: str, *, after_id: int, since: str | None, limit: int) -> dict[str, Any]: ...


class LocalPosting:
    """Posting in this process: each page in a posting session of its own.

    ``hub.posting.database.SessionLocal`` is read at call time, so the tests' rebinding of it
    applies here too.
    """

    async def page(self, stream: str, *, after_id: int, since: str | None, limit: int) -> dict[str, Any]:
        from hub.posting import database
        from hub.posting.services import export

        async with database.SessionLocal() as db:
            return await export.page(db, stream, after_id=after_id, since=since, limit=limit)


class PostingClient:
    def __init__(self, settings: Settings, *, source: Source | None = None) -> None:
        self.page_size = settings.posting_page_size
        self._source = source or LocalPosting()

    async def __aenter__(self) -> PostingClient:
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def _page(self, stream: str, after_id: int, since: str | None) -> dict[str, Any]:
        try:
            return await self._source.page(stream, after_id=after_id, since=since, limit=self.page_size)
        except Exception as exc:
            # Posting's database down, or a row its export cannot turn into a page: this stream
            # stops with the reason and the next run tries again, as an unreachable app did.
            raise PostingError(f"{stream}: {exc.__class__.__name__}: {exc}") from exc

    async def pages(self, stream: str, *, after_id: int = 0, since: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """Pages of one stream ('posts', 'engagement', 'followers', 'comments' or 'tests') from after_id.

        Each page is posting's answer: items, next_after_id, more. The caller stores a page and
        its cursor together before asking for the next.
        """
        while True:
            page = await self._page(stream, after_id, since)
            yield page
            if not page.get("more"):
                return
            if page["next_after_id"] <= after_id:  # would loop forever
                raise PostingError(f"{stream}: cursor did not advance past {after_id}")
            after_id = page["next_after_id"]
