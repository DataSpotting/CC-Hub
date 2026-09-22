"""Storing uploaded files.

Both routes used to read the whole body into memory and check the length
afterwards, so a file too big to accept still cost its full size in heap.
"""

from __future__ import annotations

import io
import tracemalloc

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.models import Author, AuthorImage
from app.uploads import UploadRejected, save_upload

PNG = b"\x89PNG\r\n\x1a\n"


@pytest_asyncio.fixture
async def client(engine, monkeypatch, tmp_path):
    from app import main as app_main
    from app import security
    from app.config import settings

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(settings, "media_root", tmp_path / "media")
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("pw")
    )
    transport = ASGITransport(app=app_main.app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://t", follow_redirects=False, timeout=120
    ) as c:
        await c.post("/login", data={"password": "pw", "next": "/"})
        yield c


@pytest_asyncio.fixture
async def author(session):
    row = Author(name="Photo Subject")
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def test_an_oversized_upload_is_refused_without_buffering_it(client, author):
    """Starlette spools the part to disk and records size, so the check is free.

    Before this, rejecting a 63 MB file still allocated 63 MB.
    """
    oversized = PNG + b"\x00" * (60 * 1024 * 1024)

    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    response = await client.post(
        f"/authors/{author.id}/images",
        files={"images": ("huge.png", io.BytesIO(oversized), "image/png")},
    )
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    assert response.status_code == 303
    grew = peak - baseline
    assert grew < 8 * 1024 * 1024, (
        f"buffered {grew / 1e6:.0f} MB to reject a {len(oversized) / 1e6:.0f} MB file"
    )


async def test_an_oversized_upload_stores_nothing(client, author, session, tmp_path):
    await client.post(
        f"/authors/{author.id}/images",
        files={"images": ("huge.png", io.BytesIO(PNG + b"\x00" * (60 << 20)),
                          "image/png")},
    )
    await session.rollback()
    rows = (await session.execute(AuthorImage.__table__.select())).all()
    assert rows == []
    assert not list((tmp_path / "media").rglob("*.png"))


async def test_a_bad_file_in_a_batch_does_not_lose_the_good_ones(
    client, author, session
):
    response = await client.post(
        f"/authors/{author.id}/images",
        files=[
            ("images", ("good.png", io.BytesIO(PNG + b"ok"), "image/png")),
            ("images", ("bad.txt", io.BytesIO(b"not an image"), "text/plain")),
        ],
    )
    assert response.status_code == 303

    await session.rollback()
    rows = (await session.execute(AuthorImage.__table__.select())).all()
    assert len(rows) == 1


async def test_a_rejected_compose_upload_leaves_nothing_on_disk(client, tmp_path):
    """compose stores the files, then can still fail validation afterwards."""
    response = await client.post(
        "/compose",
        data={"platforms": "bluesky", "content_type": "custom_text",
              "scheduled_time": "2027-01-01T09:00"},
        files=[
            ("images", ("a.png", io.BytesIO(PNG + b"one"), "image/png")),
            ("images", ("b.txt", io.BytesIO(b"nope"), "text/plain")),
        ],
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]

    leftover = list((tmp_path / "media" / "uploads").glob("*")) if (
        tmp_path / "media" / "uploads"
    ).is_dir() else []
    assert leftover == [], f"orphaned uploads left behind: {leftover}"


# --- the helper itself ---


class _Spool:
    """An UploadFile stand-in that records how much was asked for at a time."""

    def __init__(self, data: bytes, content_type: str, size: int | None):
        self._buf = io.BytesIO(data)
        self.content_type = content_type
        self.size = size
        self.filename = "x.png"
        self.reads: list[int] = []

    async def read(self, amount: int = -1) -> bytes:
        self.reads.append(amount)
        return self._buf.read(amount if amount >= 0 else None)


async def test_the_helper_never_asks_for_the_whole_file(tmp_path):
    payload = PNG + b"\x00" * (3 * 1024 * 1024)
    upload = _Spool(payload, "image/png", size=len(payload))

    await save_upload(
        upload,
        directory=tmp_path,
        allowed_types={"image/png": ".png"},
        max_bytes=10 * 1024 * 1024,
    )

    assert upload.reads, "nothing was read"
    assert all(amount > 0 for amount in upload.reads), "read the file in one go"


async def test_a_size_that_only_shows_up_while_reading_is_still_caught(tmp_path):
    """A chunked request can arrive with no length, so size may be None."""
    payload = b"\x00" * (4 * 1024 * 1024)
    upload = _Spool(payload, "image/png", size=None)

    with pytest.raises(UploadRejected):
        await save_upload(
            upload,
            directory=tmp_path,
            allowed_types={"image/png": ".png"},
            max_bytes=1024 * 1024,
        )

    assert list(tmp_path.glob("*.png")) == [], "the partial file was left behind"
