"""Authentication and credential encryption.

Two separate concerns live here:

* **Dashboard login** -- one operator, one password. The password is never
  stored; ``ADMIN_PASSWORD_HASH`` holds an Argon2 hash and the session is a
  signed, expiring cookie.
* **Platform credentials** -- Fernet-encrypted before they touch the database,
  so a database dump does not hand over posting rights to the accounts.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Callable
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from hub.posting.config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "smp_session"
_SESSION_SALT = "smp-session-v1"

_password_hasher = PasswordHasher()


# --- Dashboard password -----------------------------------------------------


def verify_password(password: str) -> bool:
    """Check a submitted password against ADMIN_PASSWORD_HASH."""
    if not settings.admin_password_hash:
        logger.error("ADMIN_PASSWORD_HASH is not set; refusing all logins")
        return False
    try:
        _password_hasher.verify(settings.admin_password_hash, password)
        return True
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


class LoginThrottle:
    """Sliding-window backoff on failed logins, per client address.

    One operator, one password, a public HTTPS endpoint and no limit on
    guesses. Argon2 makes each attempt cost something, which is real, but it
    was the only thing standing in the way.

    State is in-process, which is coherent because the app runs a single worker
    by design (see deploy/docker/Dockerfile). It resets on restart, so
    Nginx's ``limit_req`` on /login is the layer that does not -- this one is
    what protects a development server, and what gives the operator a clear
    message rather than a silent 503.

    The address comes from ``request.client.host``. In deploy/docker uvicorn
    believes X-Forwarded-For only from nginx's fixed address
    (``FORWARDED_ALLOW_IPS``), and nginx sets it to the visitor's address alone,
    taken from Cloudflare's CF-Connecting-IP only when the request came through
    the tunnel -- so it is the real peer, not anything a client put there
    itself.
    """

    def __init__(self, *, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._failures: dict[str, list[float]] = {}
        #: Every failure from any address, for the overall limit.
        self._all: list[float] = []

    def retry_after(self, client: str) -> int | None:
        """Seconds this client must wait, or None if it may try now."""
        window = settings.login_lockout_seconds
        recent = self._recent(client, window)
        overall = self._recent_overall(window)

        # Locked until the oldest failure in the window rolls out of it, for
        # whichever limit is reached (both, the later of the two).
        waits = []
        if len(recent) >= settings.login_max_attempts:
            waits.append(recent[0] + window - self._now())
        if len(overall) >= settings.login_max_attempts_overall:
            # The oldest of the failures that make up the limit, so the wait is
            # until one of them leaves the window.
            waits.append(overall[-settings.login_max_attempts_overall] + window - self._now())
        remaining = max(waits, default=0)
        return max(1, int(remaining)) if remaining > 0 else None

    def record_failure(self, client: str) -> None:
        window = settings.login_lockout_seconds
        recent = self._recent(client, window)
        recent.append(self._now())
        self._failures[client] = recent
        self._all = self._recent_overall(window)
        self._all.append(self._now())
        self._prune(window)

    def clear(self, client: str) -> None:
        """Forget a client's failures. Called on a successful login."""
        self._failures.pop(client, None)

    def _recent(self, client: str, window: float) -> list[float]:
        cutoff = self._now() - window
        return [stamp for stamp in self._failures.get(client, []) if stamp > cutoff]

    def _recent_overall(self, window: float) -> list[float]:
        cutoff = self._now() - window
        return [stamp for stamp in self._all if stamp > cutoff]

    def _prune(self, window: float) -> None:
        """Drop clients with nothing recent, so the dict cannot grow forever."""
        cutoff = self._now() - window
        self._failures = {
            client: stamps
            for client, stamps in self._failures.items()
            if any(stamp > cutoff for stamp in stamps)
        }


#: One throttle for the app, reset by a restart along with the process.
login_throttle = LoginThrottle()


# --- Session cookie ---------------------------------------------------------


def _serializer() -> URLSafeTimedSerializer:
    if not settings.session_secret:
        raise RuntimeError("SESSION_SECRET is not set")
    # The password hash is folded into the salt, so setting a new password logs
    # out every browser, a stolen cookie included. Without it a session lived
    # out its seven days whatever the password became.
    fingerprint = hashlib.sha256(settings.admin_password_hash.strip().encode()).hexdigest()
    return URLSafeTimedSerializer(settings.session_secret, salt=f"{_SESSION_SALT}|{fingerprint}")


def issue_session_token() -> str:
    return _serializer().dumps({"sub": "admin"})


def read_session_token(token: str) -> dict[str, Any] | None:
    try:
        return _serializer().loads(token, max_age=settings.session_max_age_seconds)
    except SignatureExpired:
        return None
    except BadSignature:
        logger.warning("Rejected a session cookie with a bad signature")
        return None
    except RuntimeError:
        return None


def set_session_cookie(response: Any, token: str, *, secure: bool) -> None:
    """``secure`` follows the request: the hub is plain http on the home network and over
    WireGuard, and a Secure cookie would never come back over http."""
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


def clear_session_cookie(response: Any) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def current_user(request: Request) -> str | None:
    """The logged-in user, or None. Never raises -- for optional auth."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    data = read_session_token(token)
    return data.get("sub") if data else None


def require_login(request: Request) -> str:
    """Dependency for protected routes.

    Browsers get a redirect to the login page; API clients get a 401, since a
    redirect to an HTML page is a useless answer to a fetch().
    """
    user = current_user(request)
    if user:
        return user

    accepts_html = "text/html" in request.headers.get("accept", "")
    is_api = request.url.path.startswith("/api/")

    if is_api or not accepts_html:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated"
        )

    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    raise LoginRedirect(target)


def _check_bearer(request: Request, expected: str, who: str, setting: str) -> None:
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"The {who} API is off: set {setting} in .env.",
        )
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        supplied.strip().encode(), expected.encode()
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Wrong or missing {who} token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_curator_token(request: Request) -> None:
    """Dependency for the news curator's API: a bearer token, not the login.

    Kept apart from the session on purpose -- the curator runs unattended on
    another machine, and a leaked copy of its token must not open Settings or
    the stored platform credentials. Off (503) until a token is configured.
    """
    _check_bearer(request, settings.curator_api_token, "curator", "CURATOR_API_TOKEN")


def require_metrics_token(request: Request) -> None:
    """Dependency for the read-only export the metrics app pulls from.

    Its own token, never the curator's: each app can be cut off alone, and a
    leak of one does not open the other's routes. Off (503) until configured.
    """
    _check_bearer(request, settings.metrics_api_token, "metrics", "METRICS_API_TOKEN")


class LoginRedirect(Exception):
    """Raised by require_login for browser requests; handled in main.py."""

    def __init__(self, next_url: str) -> None:
        self.next_url = next_url
        super().__init__(next_url)


def login_redirect_response(next_url: str) -> RedirectResponse:
    from urllib.parse import quote

    return RedirectResponse(
        url=f"/login?next={quote(next_url, safe='')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


LoggedIn = Depends(require_login)


# --- Credential encryption --------------------------------------------------


def _fernet() -> Fernet:
    if not settings.credential_encryption_key:
        raise RuntimeError(
            "CREDENTIAL_ENCRYPTION_KEY is not set; cannot handle platform "
            "credentials. Generate one with scripts/gen_secrets.py."
        )
    try:
        return Fernet(settings.credential_encryption_key.encode())
    except (ValueError, TypeError) as exc:
        raise RuntimeError(
            "CREDENTIAL_ENCRYPTION_KEY is not a valid Fernet key. Generate one "
            "with scripts/gen_secrets.py."
        ) from exc


def encrypt_secret(plaintext: str | None) -> str | None:
    """Encrypt a secret for storage. None and '' pass through unchanged."""
    if not plaintext:
        return None
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_secret(ciphertext: str | None) -> str | None:
    """Decrypt a stored secret.

    Returns None if the value cannot be decrypted -- which in practice means
    CREDENTIAL_ENCRYPTION_KEY was rotated. Callers treat that as 'credential
    unusable, re-enter it' rather than crashing the scheduler.
    """
    if not ciphertext:
        return None
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken:
        logger.error(
            "Could not decrypt a stored credential. CREDENTIAL_ENCRYPTION_KEY "
            "has most likely changed; re-enter the credential in /settings."
        )
        return None


def mask_secret(value: str | None) -> str:
    """Render a secret for display without revealing it."""
    if not value:
        return ""
    return "•" * 12
