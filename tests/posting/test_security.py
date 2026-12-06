"""Auth, credential encryption and redirect safety."""

from __future__ import annotations

import base64

import pytest
from itsdangerous import URLSafeTimedSerializer

from hub.posting.security import (
    _SESSION_SALT,
    decrypt_secret,
    encrypt_secret,
    hash_password,
    issue_session_token,
    mask_secret,
    read_session_token,
)

# --- credential encryption ---


def test_secrets_round_trip():
    assert decrypt_secret(encrypt_secret("hunter2-app-password")) == "hunter2-app-password"


def test_ciphertext_does_not_contain_the_plaintext():
    """The point of encrypting at rest: a database dump must not hand over
    posting rights."""
    ciphertext = encrypt_secret("SUPERSECRET-value")
    assert "SUPERSECRET" not in ciphertext
    assert ciphertext.startswith("gAAAA")  # Fernet v1 marker


def test_the_same_plaintext_encrypts_differently_each_time():
    """Fernet includes a random IV, so equal secrets are not recognisably
    equal in the database."""
    assert encrypt_secret("same") != encrypt_secret("same")


@pytest.mark.parametrize("value", [None, ""])
def test_empty_secrets_pass_through(value):
    assert encrypt_secret(value) is None
    assert decrypt_secret(value) is None


def test_undecryptable_value_returns_none_rather_than_raising():
    """A rotated key must degrade to 'credential unusable, re-enter it'
    instead of crashing the scheduler mid-run."""
    assert decrypt_secret("gAAAAABmnonsense-not-a-real-token") is None


def test_mask_never_reveals_the_value():
    masked = mask_secret("a-real-secret")
    assert "real" not in masked
    assert masked == "•" * 12
    assert mask_secret(None) == ""


# --- password hashing ---


def test_password_hash_is_not_the_password():
    hashed = hash_password("correct horse battery staple")
    assert "correct horse" not in hashed
    assert hashed.startswith("$argon2")


def test_the_same_password_hashes_differently_each_time():
    assert hash_password("same") != hash_password("same")


# --- session tokens ---


def test_session_token_round_trips():
    assert read_session_token(issue_session_token())["sub"] == "admin"


def test_a_tampered_signature_is_rejected():
    """Changed in the middle, not at the end.

    The signature is a 160-bit HMAC in 27 base64 characters, which carry 162
    bits -- so the last character has 2 bits that decode to nothing and four
    different characters produce identical bytes. Flipping it was therefore
    not a change at all about 5.6% of the time, and this test failed at that
    rate. (Nothing is wrong with the signature: a forger still needs the right
    HMAC. It was only ever a bad way to write the tamper.)
    """
    token = issue_session_token()
    middle = len(token) - 10
    tampered = (
        token[:middle] + ("A" if token[middle] != "A" else "B") + token[middle + 1 :]
    )
    assert tampered != token
    assert read_session_token(tampered) is None


def test_a_forged_payload_is_rejected():
    """What the signature is actually for: the claim cannot be swapped."""
    token = issue_session_token()
    _payload, timestamp, signature = token.split(".")
    forged = base64.urlsafe_b64encode(b'{"sub":"root"}').rstrip(b"=").decode()

    assert read_session_token(f"{forged}.{timestamp}.{signature}") is None


def test_a_token_signed_with_another_secret_is_rejected():
    other = URLSafeTimedSerializer("not the real secret", salt=_SESSION_SALT)
    assert read_session_token(other.dumps({"sub": "admin"})) is None


def test_a_new_password_ends_every_session(monkeypatch):
    from hub.posting import security

    token = issue_session_token()
    monkeypatch.setattr(security.settings, "admin_password_hash", hash_password("a new one"))
    assert read_session_token(token) is None
    assert read_session_token(issue_session_token())["sub"] == "admin"


def test_garbage_is_rejected():
    assert read_session_token("not-a-token") is None
    assert read_session_token("") is None


def test_an_expired_token_is_rejected(monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(security.settings, "session_max_age_seconds", -1)
    assert read_session_token(issue_session_token()) is None


# --- redirect safety ---


@pytest.mark.parametrize(
    "hostile",
    [
        "https://evil.com",
        "http://evil.com/path",
        "//evil.com",
        "/\\evil.com",  # browsers normalise backslashes into //
        "/\\/evil.com",
        "\\\\evil.com",
        "javascript:alert(1)",
        "/path\nSet-Cookie: x=y",  # header injection
        "",
        None,
    ],
)
def test_hostile_next_urls_collapse_to_root(hostile):
    from hub.posting.routes.auth import _safe_next

    assert _safe_next(hostile) == "/"


@pytest.mark.parametrize(
    "safe", ["/", "/quotes", "/compose?type=quote", "/settings#bluesky"]
)
def test_local_paths_are_preserved(safe):
    from hub.posting.routes.auth import _safe_next

    assert _safe_next(safe) == safe


# --- media path containment ---


@pytest.mark.parametrize(
    "escape",
    ["../../.env", "../secrets", "....//....//etc/passwd", "/etc/passwd", "a/../../b"],
)
def test_media_paths_cannot_escape_their_root(tmp_path, escape):
    from fastapi import HTTPException

    from hub.posting.routes.media import _resolve

    (tmp_path / "inside.txt").write_text("fine")

    with pytest.raises(HTTPException) as caught:
        _resolve(tmp_path, escape)
    assert caught.value.status_code == 404


def test_media_serves_a_file_inside_the_root(tmp_path):
    from hub.posting.routes.media import _resolve

    target = tmp_path / "card.png"
    target.write_bytes(b"png")
    assert _resolve(tmp_path, "card.png") == target.resolve()


# --- login throttling ---


class _Clock:
    """A hand-wound clock, so a five-minute window does not take five minutes."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def throttle_settings(monkeypatch):
    from hub.posting import security

    monkeypatch.setattr(security.settings, "login_max_attempts", 3)
    monkeypatch.setattr(security.settings, "login_lockout_seconds", 60)
    monkeypatch.setattr(security.settings, "login_max_attempts_overall", 10)


def test_failures_below_the_limit_do_not_lock(throttle_settings):
    from hub.posting.security import LoginThrottle

    throttle = LoginThrottle(now=_Clock())
    for _ in range(2):
        throttle.record_failure("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") is None


def test_the_limit_locks_the_client_out(throttle_settings):
    from hub.posting.security import LoginThrottle

    throttle = LoginThrottle(now=_Clock())
    for _ in range(3):
        throttle.record_failure("10.0.0.1")

    wait = throttle.retry_after("10.0.0.1")
    assert wait is not None and 0 < wait <= 60


def test_the_lockout_lifts_as_the_window_slides(throttle_settings):
    from hub.posting.security import LoginThrottle

    clock = _Clock()
    throttle = LoginThrottle(now=clock)
    for _ in range(3):
        throttle.record_failure("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") is not None

    clock.advance(61)
    assert throttle.retry_after("10.0.0.1") is None


def test_one_clients_failures_do_not_lock_another(throttle_settings):
    from hub.posting.security import LoginThrottle

    throttle = LoginThrottle(now=_Clock())
    for _ in range(3):
        throttle.record_failure("10.0.0.1")

    assert throttle.retry_after("10.0.0.1") is not None
    assert throttle.retry_after("10.0.0.2") is None


def test_a_successful_login_clears_the_count(throttle_settings):
    from hub.posting.security import LoginThrottle

    throttle = LoginThrottle(now=_Clock())
    for _ in range(3):
        throttle.record_failure("10.0.0.1")

    throttle.clear("10.0.0.1")
    assert throttle.retry_after("10.0.0.1") is None


def test_many_addresses_together_hit_the_overall_limit(throttle_settings):
    """A guesser spreading tries over many addresses stays under the per-address
    limit everywhere; the overall one stops it all the same."""
    from hub.posting.security import LoginThrottle

    clock = _Clock()
    throttle = LoginThrottle(now=clock)
    for n in range(9):
        throttle.record_failure(f"10.1.0.{n}")
    assert throttle.retry_after("10.2.0.1") is None

    throttle.record_failure("10.1.0.99")
    wait = throttle.retry_after("10.2.0.1")
    assert wait is not None and 0 < wait <= 60

    clock.advance(61)
    assert throttle.retry_after("10.2.0.1") is None


def test_the_overall_wait_lasts_until_one_failure_leaves_the_window(throttle_settings):
    from hub.posting.security import LoginThrottle

    clock = _Clock()
    throttle = LoginThrottle(now=clock)
    for n in range(12):
        throttle.record_failure(f"10.1.0.{n}")
        clock.advance(2)
    # The 10 newest began 4 seconds after the first; the 3rd of all leaves the
    # window first, at 4 + 60 from the start (now is 24).
    assert throttle.retry_after("10.2.0.1") == 40


def test_stale_clients_are_forgotten_rather_than_accumulating(throttle_settings):
    """One entry per address, kept forever, is a slow leak on a 1 GB droplet."""
    from hub.posting.security import LoginThrottle

    clock = _Clock()
    throttle = LoginThrottle(now=clock)
    for n in range(500):
        throttle.record_failure(f"10.0.{n // 256}.{n % 256}")

    clock.advance(61)
    throttle.record_failure("10.9.9.9")

    assert len(throttle._failures) == 1
