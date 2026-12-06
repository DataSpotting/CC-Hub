"""The dashboard's login: one password, a signed cookie, and a throttle.

The curator's ``curator/auth.py``, copied so the two apps log in the same way.
Standard library only (scrypt, HMAC). The hash is written with ``:`` rather than ``$``:
Docker Compose reads ``$`` in an env file as a variable and would mangle it.

A session cookie carries when it was issued and when it expires, signed with
``METRICS_SESSION_SECRET`` over a fingerprint of the password hash as well, so
a new password or a new secret logs every browser out.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from collections import deque

COOKIE_NAME = "metrics_session"
SESSION_DAYS = 30
#: scrypt's work factors: ~50 ms and 16 MB a try, which is the point.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1
#: Bounds on what a stored hash may ask for, so a mistyped setting cannot make
#: each login attempt take a gigabyte.
MAX_N = 2**20
MIN_PASSWORD = 12


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def _parse(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    parts = stored.strip().split(":")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, digest = _unb64(parts[4]), _unb64(parts[5])
    except ValueError:
        return None
    if not (2 <= n <= MAX_N and n & (n - 1) == 0 and 1 <= r <= 16 and 1 <= p <= 4):
        return None
    if len(salt) < 8 or len(digest) < 16:
        return None
    return n, r, p, salt, digest


def valid_hash(stored: str) -> bool:
    return _parse(stored) is not None


def verify_password(password: str, stored: str) -> bool:
    parsed = _parse(stored)
    if parsed is None:
        return False
    n, r, p, salt, digest = parsed
    tried = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p,
                           dklen=len(digest), maxmem=256 * n * r + 2**20)
    return hmac.compare_digest(tried, digest)


def _signature(secret: str, password_hash: str, payload: str) -> str:
    fingerprint = hashlib.sha256(password_hash.strip().encode()).hexdigest()
    mac = hmac.new(secret.encode(), f"{payload}|{fingerprint}".encode(), hashlib.sha256)
    return _b64(mac.digest())


def make_session(secret: str, password_hash: str, now: float) -> str:
    """``now`` is epoch seconds (``time.time()``): a naive datetime's
    ``timestamp()`` would read it as local time."""
    issued = int(now)
    payload = f"v1.{issued}.{issued + SESSION_DAYS * 86400}"
    return f"{payload}.{_signature(secret, password_hash, payload)}"


def session_valid(token: str | None, secret: str, password_hash: str, now: float) -> bool:
    if not token or not secret:
        return False
    payload, _, signature = token.rpartition(".")
    if not hmac.compare_digest(signature, _signature(secret, password_hash, payload)):
        return False
    try:
        version, issued, expires = payload.split(".")
        # A minute's grace on "issued" for a clock that steps back.
        return version == "v1" and int(issued) <= now + 60 and now < int(expires)
    except ValueError:
        return False


class LoginThrottle:
    """Failed logins, per address and in all.

    The per-address limit stops one machine guessing; the overall one is there
    because Docker can show every visitor under one gateway address, or none.
    Kept in memory: a restart forgets it, which costs a guesser a restart.
    """

    def __init__(self, per_address: int = 5, overall: int = 20,
                 window: float = 15 * 60, clock=time.monotonic) -> None:
        self.per_address = per_address
        self.overall = overall
        self.window = window
        self.clock = clock
        self._by_address: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()

    def _trim(self, times: deque[float], now: float) -> None:
        while times and times[0] <= now - self.window:
            times.popleft()

    def wait_seconds(self, address: str) -> float:
        """0 if a try is allowed now, else how long until one is."""
        now = self.clock()
        self._trim(self._all, now)
        mine = self._by_address.get(address, deque())
        self._trim(mine, now)
        waits = [0.0]
        if len(mine) >= self.per_address:
            waits.append(mine[0] + self.window - now)
        if len(self._all) >= self.overall:
            waits.append(self._all[0] + self.window - now)
        return max(waits)

    def failed(self, address: str) -> None:
        now = self.clock()
        self._by_address.setdefault(address, deque()).append(now)
        self._all.append(now)

    def succeeded(self, address: str) -> None:
        self._by_address.pop(address, None)
