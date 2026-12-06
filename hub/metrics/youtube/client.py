"""Google's YouTube APIs: sign-in with a refresh token, then the Data and Analytics APIs.

Everything here talks to Google over HTTPS with a bearer token it refreshes
itself. Nothing is logged or raised with a token, a client secret or a refresh
token in it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from ..config import Settings

TOKEN_URL = "https://oauth2.googleapis.com/token"
DATA_URL = "https://www.googleapis.com/youtube/v3"
ANALYTICS_URL = "https://youtubeanalytics.googleapis.com/v2/reports"
#: The Reporting API: bulk daily reports Google writes for a job, among them the reach report
#: (thumbnail impressions and click-through), which the Analytics API does not offer.
REPORTING_URL = "https://youtubereporting.googleapis.com/v1"
log = logging.getLogger(__name__)

SCOPES = (
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)


class YouTubeError(Exception):
    """Base: the YouTube pull could not finish; the next run tries again."""


class YouTubeAuthError(YouTubeError):
    """Sign-in failed. For a revoked or expired grant the fix is to authorise again."""


class YouTubeApiError(YouTubeError):
    def __init__(self, status: int, reason: str, message: str, where: str = "") -> None:
        super().__init__(f"HTTP {status} {reason}: {message}".strip() + (f" [{where}]" if where else ""))
        self.status, self.reason, self.message, self.where = status, reason, message, where


class QuotaExceeded(YouTubeApiError):
    """Today's allowance is spent; nothing more can be read until it resets."""


#: Seconds to wait before each retry of a call Google answered with a server error. Google's
#: 500s are often momentary; a request that still fails after these is a real refusal.
RETRY_DELAYS = (1.0, 3.0, 8.0)
TRANSIENT = (500, 502, 503, 504)
_SHOWN = ("dimensions", "filters", "startDate", "endDate", "maxResults", "startIndex", "part", "reportTypeId", "pageToken")


def where(url: str, params: dict[str, Any]) -> str:
    """Which request this was, for an error message: what was asked, never any credential."""
    kind = url.rsplit("/", 1)[-1]
    shown = []
    for key in _SHOWN:
        if key in params:
            value = str(params[key])
            if key == "filters" and len(value) > 70:
                value = f"{value[:60]}... ({value.count(',') + 1} ids)"
            shown.append(f"{key}={value}")
    return f"{kind}: " + " ".join(shown)


REAUTHORISE = (
    "Run scripts/youtube_auth.py on your own computer, put the new refresh token in "
    "metrics.env (YOUTUBE_REFRESH_TOKEN) and recreate the container."
)


def _error_fields(response: httpx.Response) -> tuple[str, str]:
    """(reason, message) out of either of Google's two error shapes."""
    try:
        body = response.json()
    except ValueError:
        return "", response.text[:200]
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        reasons = error.get("errors") or [{}]
        return str(reasons[0].get("reason", error.get("status", ""))), str(error.get("message", ""))[:300]
    if isinstance(error, str):  # the token endpoint: {"error": "invalid_grant", "error_description": ...}
        return error, str(body.get("error_description", ""))[:300]
    return "", response.text[:200]


class YouTubeClient:
    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if settings.youtube_missing:
            raise YouTubeAuthError("These settings are blank: " + ", ".join(settings.youtube_missing))
        self._settings = settings
        self._http = httpx.AsyncClient(timeout=30.0, transport=transport)
        self._token: str | None = None
        self._expires = 0.0

    async def __aenter__(self) -> YouTubeClient:
        return self

    async def __aexit__(self, *exc) -> None:
        await self._http.aclose()

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._expires - 60:
            return self._token
        s = self._settings
        try:
            response = await self._http.post(TOKEN_URL, data={
                "client_id": s.youtube_client_id.strip(), "client_secret": s.youtube_client_secret.strip(),
                "refresh_token": s.youtube_refresh_token.strip(), "grant_type": "refresh_token"})
        except httpx.HTTPError as exc:
            raise YouTubeError(f"Could not reach Google to sign in: {exc.__class__.__name__}") from exc
        if response.status_code != 200:
            reason, message = _error_fields(response)
            if reason == "invalid_client":
                # The app's own identity, not the permission: signing in again would not help.
                raise YouTubeAuthError(
                    f"Google did not accept the client ID or secret ({message}). Check YOUTUBE_CLIENT_ID and "
                    "YOUTUBE_CLIENT_SECRET in metrics.env are exactly as in Google Cloud, with no quotes or spaces "
                    "(a placeholder left in by mistake looks like this).")
            if reason in ("invalid_grant", "unauthorized_client"):
                raise YouTubeAuthError(f"Google refused the sign-in ({reason}: {message}). {REAUTHORISE}")
            raise YouTubeAuthError(f"Sign-in failed: HTTP {response.status_code} {reason} {message}")
        body = response.json()
        self._token = body["access_token"]
        self._expires = time.monotonic() + float(body.get("expires_in", 3600))
        return self._token

    async def _get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        return await self._request("GET", url, params)

    async def _request(self, method: str, url: str, params: dict[str, Any], *, body: dict[str, Any] | None = None,
                       raw: bool = False) -> Any:
        """One call with sign-in and retries: the JSON answer, or with ``raw`` the text (a report file)."""
        attempt = 0
        while True:
            headers = {"Authorization": f"Bearer {await self._access_token()}"}
            try:
                response = await self._http.request(method, url, params=params, headers=headers, json=body)
            except httpx.HTTPError as exc:
                if attempt < len(RETRY_DELAYS):
                    await asyncio.sleep(RETRY_DELAYS[attempt])
                    attempt += 1
                    continue
                raise YouTubeError(f"Could not reach Google: {exc.__class__.__name__} [{where(url, params)}]") from exc
            if response.status_code == 200:
                return response.text if raw else response.json()
            if response.status_code in TRANSIENT and attempt < len(RETRY_DELAYS):
                # Logged, so a run that only went through after retries still shows what Google did.
                reason, _ = _error_fields(response)
                log.warning("Google answered HTTP %d %s; retry %d of %d [%s]", response.status_code, reason,
                            attempt + 1, len(RETRY_DELAYS), where(url, params))
                await asyncio.sleep(RETRY_DELAYS[attempt])
                attempt += 1
                continue
            reason, message = _error_fields(response)
            if response.status_code == 403 and reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
                raise QuotaExceeded(response.status_code, reason, message, where(url, params))
            if response.status_code == 401:
                self._token = None  # a stale token; the next call signs in again
            raise YouTubeApiError(response.status_code, reason, message, where(url, params))

    async def data(self, path: str, **params: Any) -> dict[str, Any]:
        """YouTube Data API v3, e.g. data("channels", part="id", mine="true")."""
        return await self._get(f"{DATA_URL}/{path}", params)

    async def channel_title(self) -> str:
        """Who these keys sign in as: the admin page's check before it saves them."""
        items = (await self.data("channels", part="snippet", mine="true")).get("items") or []
        if not items:
            raise YouTubeError("Signed in, but this Google account has no YouTube channel.")
        return items[0].get("snippet", {}).get("title") or items[0].get("id", "")

    async def analytics(self, **params: Any) -> dict[str, Any]:
        """YouTube Analytics API v2 reports.query."""
        return await self._get(ANALYTICS_URL, params)

    async def reporting(self, path: str, **params: Any) -> dict[str, Any]:
        """YouTube Reporting API v1, read: e.g. reporting("jobs") or reporting("jobs/<id>/reports")."""
        return await self._get(f"{REPORTING_URL}/{path}", params)

    async def reporting_create(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """YouTube Reporting API v1, create: the one call that is not a read (asking Google to start
        writing a daily report). The read-only analytics permission allows it."""
        return await self._request("POST", f"{REPORTING_URL}/{path}", {}, body=body)

    async def download(self, url: str) -> str:
        """A report file from its ``downloadUrl``: CSV text (httpx undoes the gzip)."""
        return await self._request("GET", url, {}, raw=True)
