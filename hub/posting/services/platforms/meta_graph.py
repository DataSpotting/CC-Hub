"""What the Meta adapters share: the Graph API's error format and signing.

Facebook, Threads and (later) Instagram all answer failures the same way --
``{"error": {"message", "type", "code", "error_subcode", "is_transient"}}`` --
and the numeric ``code`` is what says whether trying again could help. The
retry logic in posting_service reads the flags set here, so getting the table
wrong means a revoked token is retried three times, or a rate limit never is.
"""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

import httpx

from app.config import settings
from services.platforms.base import PlatformError

#: Pinned rather than left to float: Meta changes behaviour between versions,
#: and an unpinned call silently moves to whatever the app's default is. v25.0
#: shipped in February 2026 and is supported for two years from then.
GRAPH_VERSION = "v25.0"

TIMEOUT = httpx.Timeout(30.0, connect=10.0)

#: The token is bad, expired, or lacks a permission. Retrying cannot fix it.
_CREDENTIAL_CODES = {102, 190, 10} | set(range(200, 300))
#: App, user or Page request limits. Worth retrying, later.
_RATE_CODES = {4, 17, 32, 613, 80001}
#: The request itself is wrong; sending it again is pointless.
_CONTENT_CODES = {100, 506}
#: "Temporarily blocked for policy reasons." Not something a retry clears.
_POLICY_CODES = {368}
#: Meta's own "unknown" and "service unavailable".
_TRANSIENT_CODES = {1, 2}
#: (code, subcode) for "the container you just created does not exist yet".
#: Threads' publish endpoint can lag behind container creation. Scoped to the
#: subcode: code 24 alone also means an object that really is missing.
CONTAINER_NOT_READY = (24, 4279009)
#: Instagram's rolling 100-posts-per-24h cap. Code/subcode per the handoff
#: notes this adapter was built from -- not yet confirmed against a live
#: account or Meta's current docs, same caveat as the rest of the Meta work.
#: Unlike a rate limit, waiting out the existing retry backoff
#: (RETRY_BACKOFF_MINUTES in posting_service, minutes not hours) cannot help.
INSTAGRAM_POST_CAP = (4, 2207042)


def is_container_not_ready(error: PlatformError) -> bool:
    """Whether a Graph error is the publish-before-the-container-exists race."""
    body = error.response if isinstance(error.response, dict) else {}
    return (body.get("code"), body.get("error_subcode")) == CONTAINER_NOT_READY


def public_url_for(path: Path) -> str | None:
    """The address Meta can fetch an image from, or None if it has none.

    Only generated cards are public -- Nginx serves /media/generated/ without
    a login, because this is exactly what it is for. Uploads and author photos
    are deliberately not, so they cannot be sent to Threads or Instagram at all.
    """
    try:
        resolved = Path(path).resolve()
        resolved.relative_to(settings.generated_dir.resolve())
    except (OSError, ValueError):
        return None
    return f"{settings.public_base_url}/media/generated/{resolved.name}"


def appsecret_proof(app_secret: str, access_token: str) -> str:
    """HMAC of the token, which an app with "Require App Secret" insists on.

    Proves the caller holds the app secret as well as the token, so a leaked
    token alone cannot be used against the API.
    """
    return hmac.new(
        app_secret.encode("utf-8"), access_token.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def graph_error(response: httpx.Response, *, platform: str, action: str) -> PlatformError:
    """Turn a failed Graph response into a PlatformError with the right flags."""
    status = response.status_code
    try:
        body = response.json().get("error") or {}
    except (ValueError, AttributeError):
        body = {}

    code = body.get("code")
    subcode = body.get("error_subcode")
    message = (body.get("message") or response.text or "").strip()[:300]
    detail = f"{message} (code {code}" + (f", subcode {subcode})" if subcode else ")")

    common = {"http_status": status, "response": body or response.text[:300]}

    if code in _CREDENTIAL_CODES:
        return PlatformError(
            f"{platform} rejected the token for this {action}: {detail}. The token "
            "has expired, been revoked, or is missing a permission -- generate a "
            "new one and save it in Settings.",
            retryable=False,
            **common,
        )

    if (code, subcode) == INSTAGRAM_POST_CAP:
        return PlatformError(
            f"{platform} has reached its rolling 100-posts-per-24h cap: {detail}. "
            "Retrying will not help until the window rolls forward.",
            retryable=False,
            **common,
        )

    if code in _RATE_CODES or status == 429:
        return PlatformError(
            f"{platform} rate limited this {action}: {detail}",
            retryable=True,
            rate_limited=True,
            **common,
        )

    if code in _CONTENT_CODES:
        return PlatformError(
            f"{platform} rejected the content: {detail}",
            retryable=False,
            invalid_content=True,
            **common,
        )

    if code in _POLICY_CODES:
        return PlatformError(
            f"{platform} has temporarily blocked this account from posting: {detail}",
            retryable=False,
            **common,
        )

    transient = (
        code in _TRANSIENT_CODES
        or (code, subcode) == CONTAINER_NOT_READY
        or body.get("is_transient") is True
        or status >= 500
    )
    return PlatformError(
        f"{platform} {action} failed with HTTP {status}: {detail}",
        retryable=transient,
        **common,
    )


def network_error(exc: httpx.RequestError, *, platform: str, action: str) -> PlatformError:
    return PlatformError(
        f"Could not reach {platform} to {action}: {exc}",
        retryable=True,
        response=str(exc),
    )
