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

from hub.posting.config import settings
from hub.posting.services import r2
from hub.posting.services.platforms.base import (
    SENT_THEN_LOST,
    PlatformError,
    maybe_published,
)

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


def no_r2(platform: str) -> str:
    """Why ``platform`` cannot take a photo while R2 is not set up."""
    return (
        f"{platform} fetches photos from a public address, and R2 is not set up "
        "(R2_ACCOUNT_ID, R2_BUCKET, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and an https "
        "R2_PUBLIC_URL in the hub's settings). Text posts work without it."
    )


def public_url_for(path: Path) -> str | None:
    """The address Meta will fetch an image from, or None if it can have none.

    Only the sendable copies under ``generated/`` (an image post's JPEGs, quote cards) are
    ever put in R2, and only when R2 is set up; uploads and author photos never leave the
    hub, so they cannot be sent to Threads or Instagram at all. Nothing is uploaded here:
    ``fetchable_url`` does that, just before the container that names it is made.
    """
    if not r2.configured():
        return None
    try:
        resolved = Path(path).resolve()
        resolved.relative_to(settings.generated_dir.resolve())
    except (OSError, ValueError):
        return None
    return r2.public_url(resolved)


async def fetchable_url(path: Path) -> str:
    """Put ``path`` in R2 and return the address Meta fetches it from.

    Uploaded at send time, not when the copy is made, so a photo is public only for the
    minute between its post and ``clear_post_media``. The name is the same every time, so a
    retry overwrites rather than adds. A failed upload is retryable: nothing is posted yet.
    """
    url = public_url_for(path)
    if url is None:
        raise PlatformError(
            f"{Path(path).name} cannot be made public for Meta to fetch.",
            invalid_content=True,
        )
    try:
        return await r2.put(Path(path).resolve())
    except r2.R2Error as exc:
        raise PlatformError(f"The photo could not be put in R2: {exc}", retryable=True) from exc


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
    body = _error_body(response)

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


def network_error(
    exc: httpx.RequestError, *, platform: str, action: str, publishes: bool = False
) -> PlatformError:
    """``publishes`` marks the call that makes the post live (Facebook's feed
    and photo posts, Threads' and Instagram's media_publish): a timeout there
    may have published, so it is not retried -- see ``maybe_published``."""
    if publishes and isinstance(exc, SENT_THEN_LOST):
        return maybe_published(platform, action, exc)
    return PlatformError(
        f"Could not reach {platform} to {action}: {exc}",
        retryable=True,
        response=str(exc),
    )


# --- Reading numbers back ------------------------------------------------------

#: "Object does not exist, cannot be loaded due to missing permissions, or does
#: not support this operation" -- for a post this token made, the first: it was
#: deleted. Ambiguous on its own, which is why a post is only marked removed
#: after it is seen gone on two days (engagement_service).
GONE = (100, 33)


def _error_body(response: httpx.Response) -> dict:
    """Graph's ``error`` object, or {} for a body that is not shaped like one
    (a proxy's HTML page, a JSON list, ``{"error": "text"}``)."""
    try:
        body = response.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def is_gone(response: httpx.Response) -> bool:
    body = _error_body(response)
    return (body.get("code"), body.get("error_subcode")) == GONE or response.status_code == 404


def is_permission_error(response: httpx.Response) -> bool:
    """A token that can post but may not read numbers: code 10, or the 200s."""
    code = _error_body(response).get("code")
    return code == 10 or (isinstance(code, int) and 200 <= code < 300)


def _from_epoch(value: object):
    from datetime import UTC, datetime

    try:
        seconds = int(value or 0)
    except (TypeError, ValueError):
        return None
    # 0 is Meta's "never".
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None) if seconds > 0 else None


async def debug_token(client: httpx.AsyncClient, auth: dict, *, platform: str):
    """Meta's own account of a token: valid or not, and when it and its data
    access expire. Asked with the token itself, so no app token is needed."""
    from hub.posting.services.platforms.base import TokenCheck

    try:
        response = await client.get(
            "/debug_token", params={**auth, "input_token": auth["access_token"]}
        )
    except httpx.RequestError as exc:
        raise network_error(exc, platform=platform, action="token check") from exc
    if response.status_code != 200:
        body = _error_body(response)
        if body.get("code") == 190:
            return TokenCheck(valid=False, reason=str(body.get("message") or "Meta says the token is invalid."))
        raise graph_error(response, platform=platform, action="token check")
    data = (_read_json(response, platform=platform, action="token check")).get("data") or {}
    if not data.get("is_valid"):
        reason = (data.get("error") or {}).get("message") or "Meta says the token is no longer valid."
        return TokenCheck(valid=False, reason=str(reason))
    return TokenCheck(
        valid=True,
        expires_at=_from_epoch(data.get("expires_at")),
        data_access_expires_at=_from_epoch(data.get("data_access_expires_at")),
    )


async def graph_get(
    client: httpx.AsyncClient,
    path: str,
    params: dict,
    *,
    platform: str,
    action: str,
    account_path: str | None = None,
) -> dict:
    """GET a Graph object for numbers: PostGone when it no longer exists.

    Facebook answers a deleted Page post with code 10 -- "does not exist,
    cannot be loaded due to missing permission ..." -- the same code as a
    token that may not read. With ``account_path`` (the Page) that answer is
    told apart with the same token: the Page reads but the post will not even
    give its id, so the post is gone; the post gives its id, so it exists and
    only its numbers are refused; the Page will not read, so it is the token.
    A "gone" here is only a sighting -- ``seen_gone`` wants two, a day apart,
    before a post is marked removed.
    """
    from hub.posting.services.platforms.base import PostGone

    try:
        response = await client.get(path, params=params)
    except httpx.RequestError as exc:
        raise network_error(exc, platform=platform, action=action) from exc
    if response.status_code != 200:
        if is_gone(response) and not is_permission_error(response):
            raise PostGone(path)
        if account_path and _error_body(response).get("code") == 10:
            auth = {k: v for k, v in params.items() if k in ("access_token", "appsecret_proof")}
            try:
                account = await client.get(account_path, params={**auth, "fields": "id"})
                bare = await client.get(path, params={**auth, "fields": "id"})
            except httpx.RequestError:
                account = bare = None
            if account is not None and account.status_code == 200 and bare.status_code != 200:
                raise PostGone(path)
        raise graph_error(response, platform=platform, action=action)
    return _read_json(response, platform=platform, action=action)


def _read_json(response: httpx.Response, *, platform: str, action: str) -> dict:
    """A successful read's body; one that is not a JSON object is worth another try."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise PlatformError(
            f"{platform} answered the {action} with something that is not JSON.",
            retryable=True,
            response=response.text[:300],
        )
    return body


async def graph_insights(
    client: httpx.AsyncClient, path: str, params: dict, *, platform: str, permission: str
) -> tuple[dict[str, int], str | None]:
    """A post's insights as {metric: value}, or why they could not be read.

    Insights need their own permission; without it the basic numbers still
    count, so this never raises for a permission -- it says which is missing.
    One metric Meta refuses ("invalid metric", code 100) fails the whole call,
    so the metrics are then asked for one at a time: a retired one costs only
    itself, and the note names it.
    """
    try:
        response = await client.get(path, params=params)
    except httpx.RequestError as exc:
        raise network_error(exc, platform=platform, action="reading insights") from exc
    if response.status_code != 200:
        if is_permission_error(response):
            return {}, f"views and reach need the {permission} permission"
        if _error_body(response).get("code") == 100:
            metrics = [m for m in str(params.get("metric") or "").split(",") if m]
            if len(metrics) > 1:
                return await _insights_one_by_one(client, path, params, metrics,
                                                  platform=platform, permission=permission)
            return {}, f"Meta does not offer {metrics[0] if metrics else 'that metric'} for this post"
        raise graph_error(response, platform=platform, action="reading insights")
    return _insight_values(response), None


async def _insights_one_by_one(
    client: httpx.AsyncClient, path: str, params: dict, metrics: list[str], *, platform: str, permission: str
) -> tuple[dict[str, int], str | None]:
    values: dict[str, int] = {}
    refused: list[str] = []
    for metric in metrics:
        got, note = await graph_insights(client, path, {**params, "metric": metric},
                                         platform=platform, permission=permission)
        if note and "permission" in note:
            return values, note
        values.update(got)
        if note:
            refused.append(metric)
    return values, (f"Meta does not offer {', '.join(refused)} for this post" if refused else None)


def _insight_values(response: httpx.Response) -> dict[str, int]:
    """Each metric's total. Facebook can answer one metric twice -- its
    lifetime total and then a row per day (post_total_media_view_unique does)
    -- so a lifetime row wins and a daily one is used only when it is all there
    is; taking the last row read recorded one day's number as the post's."""
    values: dict[str, int] = {}
    lifetime: set[str] = set()
    for row in (response.json() or {}).get("data") or []:
        name = row.get("name")
        value = None
        if isinstance(row.get("total_value"), dict):
            value = row["total_value"].get("value")
        elif row.get("values"):
            value = (row["values"][0] or {}).get("value")
        if not name or not isinstance(value, int | float) or name in lifetime:
            continue
        period = row.get("period")
        if period in (None, "lifetime") or name not in values:
            values[name] = int(value)
        if period in (None, "lifetime"):
            lifetime.add(name)
    return values
