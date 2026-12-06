"""A fake droplet and a fake Ollama for the Phase 2 tests."""

from __future__ import annotations

import json
from typing import Any

import httpx


class FakeDroplet:
    """Enough of posting's hand-off (``hub.posting.services.curator_handoff``) to exercise
    the curator, in place of ``handoff.LocalPosting``.

    ``calls`` records every call and every sleep in order, so a test can check the sequence.
    A refusal raises posting's own ``HandoffRefused``, so the client's translation is tested.
    ``down`` makes every call fail as a broken posting database would.
    """

    def __init__(self, *, refuse: dict[str, str] | None = None, down: bool = False) -> None:
        self.calls: list[str] = []
        self.posts: dict[int, dict[str, Any]] = {}
        self.by_key: dict[str, int] = {}
        self.refuse = refuse or {}
        self.down = down
        self.next_id = 100
        self.submitted: list[dict[str, Any]] = []
        #: media_id -> bytes, as store_photo copied them.
        self.media: dict[str, bytes] = {}

    async def sleep(self, seconds: float) -> None:
        self.calls.append(f"sleep {seconds:g}")

    def _enter(self, call: str) -> None:
        if self.down:
            raise ConnectionRefusedError("posting's database is down")
        self.calls.append(call)

    async def platforms(self) -> dict[str, Any]:
        self._enter("platforms")
        return {"platforms": [
            {"name": "bluesky", "max_text_length": 300, "supports_link_comment": True,
             "supports_link_card": True, "supports_threads": True},
            {"name": "mastodon", "max_text_length": 500, "supports_link_comment": False,
             "supports_threads": True},
            {"name": "facebook", "max_text_length": None, "supports_link_comment": True},
            {"name": "threads", "max_text_length": 500, "supports_link_comment": True,
             "supports_threads": True},
        ]}

    async def store_photo(self, path, content_type: str) -> str:
        self._enter("store_photo")
        media_id = f"m{len(self.media) + 1}.png"
        self.media[media_id] = path.read_bytes()
        return media_id

    async def hand_over(self, payload: dict[str, Any]) -> dict[str, Any]:
        from hub.posting.services.curator_handoff import HandoffRefused

        self._enter("validate" if payload.get("validate_only") else "hand_over")
        body = json.loads(json.dumps(payload))  # as the hand-off sees it: plain data
        unknown = [m for m in body.get("images", []) if m not in self.media]
        if unknown:
            raise HandoffRefused("store them again", unknown_images=unknown)
        verdicts = {
            name: ({"ok": False, "error": self.refuse[name]} if name in self.refuse
                   else {"ok": True})
            for name in body["platforms"]
        }
        ok = all(v["ok"] for v in verdicts.values())
        if body.get("validate_only"):
            return {"ok": ok, "platforms": verdicts}
        if not ok:
            raise HandoffRefused("no", platforms=verdicts)
        if body["idempotency_key"] in self.by_key:
            return {"id": self.by_key[body["idempotency_key"]], "status": "pending", "duplicate": True}
        post_id = self.next_id
        self.next_id += 1
        self.by_key[body["idempotency_key"]] = post_id
        self.submitted.append(body)
        if body.get("scheduled_time"):
            # Held until its time, as posting does; a test moves it on with ``post_it``.
            self.posts[post_id] = {"id": post_id, "status": "pending",
                                   "scheduled_time": _naive(body["scheduled_time"]),
                                   "posted_at": None, "platforms": {}}
            return {"id": post_id, "status": "pending", "platforms": verdicts}
        self.posts[post_id] = {"id": post_id, "status": "posted",
                               "posted_at": "2026-09-30T15:00:00", "platforms": {
                                   name: {"status": "success", "permalink": f"https://{name}.test/1",
                                          "link_comment": "ok: c1" if name == "facebook" else None}
                                   for name in body["platforms"]}}
        return {"id": post_id, "status": "pending", "platforms": verdicts}

    async def statuses(self, ids: list[int]) -> list[dict[str, Any]]:
        self._enter("statuses")
        return [self.posts[i] for i in ids if i in self.posts]

    def _pending(self, post_id: int, doing: str) -> None:
        from hub.posting.services.curator_handoff import HandoffRefused

        if self.posts[post_id]["status"] != "pending":
            raise HandoffRefused(f"Post is posted; only a pending post can be {doing}.", kind="conflict")

    async def reschedule(self, post_id: int, when) -> dict[str, Any]:
        self._enter(f"reschedule {post_id}")
        self._pending(post_id, "moved")
        self.posts[post_id]["scheduled_time"] = _naive(when.isoformat())
        return {"id": post_id, "status": "pending", "scheduled_time": self.posts[post_id]["scheduled_time"]}

    async def cancel(self, post_id: int) -> dict[str, Any]:
        self._enter(f"cancel {post_id}")
        self._pending(post_id, "cancelled")
        self.posts[post_id]["status"] = "cancelled"
        return {"id": post_id, "status": "cancelled"}

    def post_it(self, post_id: int) -> None:
        """Posting's scheduler firing: the held post goes out."""
        self.posts[post_id].update(status="posted", posted_at="2026-10-02T13:00:00", platforms={
            "bluesky": {"status": "success", "permalink": "https://bluesky.test/1"}})

    def client(self, settings=None):
        from hub.curator.handoff import PostingClient

        return PostingClient(settings, posting=self, sleep=self.sleep)


def _naive(raw: str) -> str:
    """What the droplet stores and reports back: naive UTC, ISO."""
    from datetime import UTC, datetime

    when = datetime.fromisoformat(raw)
    if when.tzinfo is not None:
        when = when.astimezone(UTC).replace(tzinfo=None)
    return when.isoformat()


def ollama_json(*replies):
    """An Ollama that answers each chat with the next reply (the last repeats)."""
    queue = list(replies)
    seen: list[dict] = []

    def handler(request):
        if request.url.path == "/api/embed":
            # No embedding model; see conftest.no_embedding.
            return httpx.Response(404, json={"error": "model not found"})
        seen.append(json.loads(request.content))
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(200, json={"message": {"content": content}})

    return handler, seen
