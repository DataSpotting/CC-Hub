"""R2 stood in for: the settings set, and uploads recorded rather than sent.

Threads and Instagram need R2 for any photo (``hub/posting/services/r2.py``). A test that
posts one calls ``use_r2(monkeypatch)``; the photos Meta would fetch come back as
``R2_PUBLIC/<object name>``, and the returned dict lists what was "uploaded" and deleted.
"""

from __future__ import annotations

from pathlib import Path

from hub.posting.config import settings
from hub.posting.services import r2

R2_PUBLIC = "https://media.example.com"


def use_r2(monkeypatch) -> dict[str, list[Path]]:
    monkeypatch.setattr(settings, "r2_account_id", "acct")
    monkeypatch.setattr(settings, "r2_bucket", "hub-photos")
    monkeypatch.setattr(settings, "r2_access_key_id", "AKID")
    monkeypatch.setattr(settings, "r2_secret_access_key", "secret")
    monkeypatch.setattr(settings, "r2_public_url", R2_PUBLIC)
    seen: dict[str, list[Path]] = {"put": [], "deleted": []}

    async def put(path, *, transport=None):
        seen["put"].append(Path(path))
        return r2.public_url(path)

    async def delete(paths, *, transport=None):
        seen["deleted"].extend(Path(p) for p in paths)
        return len(paths)

    monkeypatch.setattr(r2, "put", put)
    monkeypatch.setattr(r2, "delete", delete)
    return seen


def r2_url(path: Path) -> str:
    return f"{R2_PUBLIC}/{r2.object_name(Path(path))}"
