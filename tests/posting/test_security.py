"""Auth, credential encryption and redirect safety."""

from __future__ import annotations

import base64

import pytest
from itsdangerous import URLSafeTimedSerializer

from app.security import (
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


def test_garbage_is_rejected():
    assert read_session_token("not-a-token") is None
    assert read_session_token("") is None


def test_an_expired_token_is_rejected(monkeypatch):
    from app import security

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
    from app.routes.auth import _safe_next

    assert _safe_next(hostile) == "/"


@pytest.mark.parametrize(
    "safe", ["/", "/quotes", "/compose?type=quote", "/settings#bluesky"]
)
def test_local_paths_are_preserved(safe):
    from app.routes.auth import _safe_next

    assert _safe_next(safe) == safe


# --- media path containment ---


@pytest.mark.parametrize(
    "escape",
    ["../../.env", "../secrets", "....//....//etc/passwd", "/etc/passwd", "a/../../b"],
)
def test_media_paths_cannot_escape_their_root(tmp_path, escape):
    from fastapi import HTTPException

    from app.routes.media import _resolve

    (tmp_path / "inside.txt").write_text("fine")

    with pytest.raises(HTTPException) as caught:
        _resolve(tmp_path, escape)
    assert caught.value.status_code == 404


def test_media_serves_a_file_inside_the_root(tmp_path):
    from app.routes.media import _resolve

    target = tmp_path / "card.png"
    target.write_bytes(b"png")
    assert _resolve(tmp_path, "card.png") == target.resolve()
