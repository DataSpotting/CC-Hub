"""A fake droplet and a fake Ollama for the Phase 2 tests."""

from __future__ import annotations

import json
from typing import Any

import httpx


class FakeDroplet:
    """Enough of the posting app's /api/curator/* to exercise the curator.

    ``calls`` records every request and every sleep in order, so a test can
    check the wake -> wait -> submit sequence.
    """

    def __init__(self, *, refuse: dict[str, str] | None = None, down: bool = False) -> None:
        self.calls: list[str] = []
        self.posts: dict[int, dict[str, Any]] = {}
        self.by_key: dict[str, int] = {}
        self.refuse = refuse or {}
        self.down = down
        self.next_id = 100
        self.submitted: list[dict[str, Any]] = []

    async def sleep(self, seconds: float) -> None:
        self.calls.append(f"sleep {seconds:g}")

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.headers.get("authorization") != "Bearer tok":
            return httpx.Response(401, json={"detail": "nope"})
        if path == "/api/curator/platforms":
            return httpx.Response(200, json={"platforms": [
                {"name": "bluesky", "max_text_length": 300, "supports_link_comment": False},
                {"name": "mastodon", "max_text_length": 500, "supports_link_comment": False},
                {"name": "facebook", "max_text_length": None, "supports_link_comment": True},
                {"name": "threads", "max_text_length": 500, "supports_link_comment": True},
            ]})
        if path == "/api/curator/posts" and request.method == "POST":
            body = json.loads(request.content)
            verdicts = {
                name: ({"ok": False, "error": self.refuse[name]} if name in self.refuse
                       else {"ok": True})
                for name in body["platforms"]
            }
            ok = all(v["ok"] for v in verdicts.values())
            if body.get("validate_only"):
                return httpx.Response(200, json={"ok": ok, "platforms": verdicts})
            if not ok:
                return httpx.Response(422, json={"error": "no", "platforms": verdicts})
            if body["idempotency_key"] in self.by_key:
                post_id = self.by_key[body["idempotency_key"]]
                return httpx.Response(200, json={"id": post_id, "status": "pending",
                                                  "duplicate": True})
            post_id = self.next_id
            self.next_id += 1
            self.by_key[body["idempotency_key"]] = post_id
            self.submitted.append(body)
            self.posts[post_id] = {"id": post_id, "status": "posted",
                                   "posted_at": "2026-09-30T15:00:00", "platforms": {
                                       name: {"status": "success", "permalink": f"https://{name}.test/1",
                                              "link_comment": "ok: c1" if name == "facebook" else None}
                                       for name in body["platforms"]}}
            return httpx.Response(201, json={"id": post_id, "status": "pending",
                                              "platforms": verdicts})
        if path == "/api/curator/posts" and request.method == "GET":
            ids = [int(i) for i in request.url.params["ids"].split(",")]
            return httpx.Response(200, json={"posts": [self.posts[i] for i in ids
                                                        if i in self.posts]})
        if path.endswith("/cancel"):
            post_id = int(path.split("/")[-2])
            self.posts[post_id]["status"] = "cancelled"
            return httpx.Response(200, json={"id": post_id, "status": "cancelled"})
        return httpx.Response(404, json={})

    def client(self, settings):
        from curator.droplet import DropletClient

        return DropletClient(
            settings, transport=httpx.MockTransport(self.handler), sleep=self.sleep
        )


def ollama_json(*replies):
    """An Ollama that answers each chat with the next reply (the last repeats)."""
    queue = list(replies)
    seen: list[dict] = []

    def handler(request):
        seen.append(json.loads(request.content))
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(200, json={"message": {"content": content}})

    return handler, seen
