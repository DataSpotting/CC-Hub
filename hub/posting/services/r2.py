"""Cloudflare R2: where Threads and Instagram fetch a post's photos from.

Meta's servers download a post's picture from a public https address rather than taking the
bytes. With nothing in the hub reachable from the internet (the operator's decision: home
network and WireGuard only), each photo bound for Threads or Instagram is put in a public R2
bucket just before the post, under a name nobody can guess, and deleted with the post's other
media a minute after it went out (``posting_service.clear_post_media``). A lifecycle rule on the
bucket deletes anything older than a day, as the backstop for a delete that never ran.
Facebook, Bluesky and Mastodon take the file itself and never touch R2.

**The name** is an HMAC of the local file's name (``post-<id>[-n].jpg``) under the secret key:
the same file always gets the same name, so a retry overwrites rather than adds and the
cleanup can work the name out again after the file is gone, while nobody without the key can
list or guess one.

**The token** (``R2_ACCESS_KEY_ID`` / ``R2_SECRET_ACCESS_KEY``) should be an R2 API token with
Object Read & Write on that one bucket only. Requests are signed with AWS Signature Version 4
(R2 speaks the S3 API), by hand over httpx: the signing is a page of code and an SDK would be
the largest dependency in the app. Only run against fakes here; check the first real posts.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from hub.posting.config import settings

logger = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(60.0, connect=10.0)
REGION = "auto"
SERVICE = "s3"
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif"}


class R2Error(RuntimeError):
    """An upload R2 refused or that could not be made. The message says which."""


def configured() -> bool:
    """All five R2 settings, with an https public address (``settings.media_is_public``)."""
    return settings.media_is_public


def object_name(path: Path) -> str:
    """The bucket's name for a local file: unguessable, and the same every time."""
    path = Path(path)
    digest = hmac.new(settings.r2_secret_access_key.encode(), path.name.encode(), hashlib.sha256).hexdigest()
    return digest[:32] + path.suffix.lower()


def public_url(path: Path) -> str:
    return f"{settings.r2_public_url.rstrip('/')}/{object_name(path)}"


def _endpoint() -> str:
    return f"https://{settings.r2_account_id.strip()}.r2.cloudflarestorage.com"


# --- Signature Version 4 ----------------------------------------------------------------


def _sign(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode(), hashlib.sha256).digest()


def signed_headers(method: str, url: str, headers: dict[str, str], payload_hash: str, *,
                   access_key: str, secret_key: str, region: str = REGION,
                   service: str = SERVICE, now: datetime | None = None) -> dict[str, str]:
    """``headers`` plus ``x-amz-date``, ``x-amz-content-sha256`` and ``Authorization`` for a
    request with no query string. Pure, so a published test vector can check it."""
    now = now or datetime.now(UTC)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    parts = httpx.URL(url)
    signed = {k.lower(): v.strip() for k, v in headers.items()}
    signed.update({"host": parts.host, "x-amz-date": stamp, "x-amz-content-sha256": payload_hash})
    names = sorted(signed)
    canonical = "\n".join([
        method,
        quote(parts.path, safe="/-_.~"),
        "",
        "".join(f"{name}:{signed[name]}\n" for name in names),
        ";".join(names),
        payload_hash,
    ])
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _sign(_sign(_sign(_sign(f"AWS4{secret_key}".encode(), day), region), service), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    result = {k: v for k, v in signed.items() if k != "host"}
    result["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                               f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return result


async def _request(method: str, name: str, body: bytes = b"", content_type: str | None = None,
                   transport: httpx.AsyncBaseTransport | None = None) -> httpx.Response:
    url = f"{_endpoint()}/{settings.r2_bucket.strip()}/{name}"
    headers = {"content-type": content_type} if content_type else {}
    headers = signed_headers(method, url, headers, hashlib.sha256(body).hexdigest(),
                             access_key=settings.r2_access_key_id.strip(),
                             secret_key=settings.r2_secret_access_key.strip())
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
        return await client.request(method, url, content=body, headers=headers)


async def put(path: Path, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Upload ``path`` and return its public address. Raises R2Error."""
    path = Path(path)
    try:
        body = path.read_bytes()
    except OSError as exc:
        raise R2Error(f"{path.name} could not be read for upload: {exc}") from exc
    try:
        response = await _request("PUT", object_name(path), body,
                                  CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream"),
                                  transport)
    except httpx.HTTPError as exc:
        raise R2Error(f"R2 could not be reached ({exc.__class__.__name__}).") from exc
    if response.status_code >= 300:
        raise R2Error(f"R2 refused the upload (HTTP {response.status_code}): {response.text[:200]}")
    return public_url(path)


async def delete(paths: list[Path], *, transport: httpx.AsyncBaseTransport | None = None) -> int:
    """Delete these files' copies from R2. Never raises: the bucket's lifecycle rule clears
    anything left. Returns how many were deleted (R2 answers 204 for a name it never had)."""
    if not configured():
        return 0
    deleted = 0
    for path in paths:
        try:
            response = await _request("DELETE", object_name(path), transport=transport)
        except httpx.HTTPError as exc:
            logger.info("Could not delete %s from R2: %s", path.name, exc)
            continue
        if response.status_code < 300:
            deleted += 1
        else:
            logger.info("R2 refused to delete %s: HTTP %s", path.name, response.status_code)
    return deleted
