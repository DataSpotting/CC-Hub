"""Authentication and credential encryption.

Two separate concerns live here:

* **Dashboard login** -- one operator, one password. The password is never
  stored; ``ADMIN_PASSWORD_HASH`` holds an Argon2 hash and the session is a
  signed, expiring cookie.
* **Platform credentials** -- Fernet-encrypted before they touch the database,
  so a database dump does not hand over posting rights to the accounts.
"""

from __future__ import annotations

import logging
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import settings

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


# --- Session cookie ---------------------------------------------------------


def _serializer() -> URLSafeTimedSerializer:
    if not settings.session_secret:
        raise RuntimeError("SESSION_SECRET is not set")
    return URLSafeTimedSerializer(settings.session_secret, salt=_SESSION_SALT)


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


def set_session_cookie(response: Any, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=settings.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.cookies_secure,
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
