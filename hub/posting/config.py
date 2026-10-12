"""Application settings, loaded from the environment / .env file."""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Database ---
    database_url: str = (
        "mysql+asyncmy://smp:devpass@127.0.0.1:3307/social_media_posting"
    )

    # --- App ---
    app_host: str = "127.0.0.1"
    app_port: int = 8080
    app_timezone: str = "America/New_York"
    public_base_url: str = "http://127.0.0.1:8080"
    log_level: str = "INFO"

    # --- Safety ---
    dry_run: bool = True

    # --- Secrets ---
    credential_encryption_key: str = ""
    session_secret: str = ""
    admin_password_hash: str = ""
    session_max_age_seconds: int = 604800
    # Failed logins allowed from one address within the lockout window. The
    # operator has one password and the dashboard holds live posting
    # credentials, so guessing has to cost something more than Argon2's time.
    login_max_attempts: int = 8
    login_lockout_seconds: int = 300
    # Bearer token the news curator (a separate program on the operator's PC)
    # sends to hand over approved posts. Empty turns that API off entirely.
    curator_api_token: str = ""
    #: The news curator page's origin (e.g. http://127.0.0.1:8001). Only when set does
    #: Compose, opened from the curator, send a finished meme or card back to it.
    curator_origin: str = ""

    # Key for the GIF search on Compose (GIPHY, free from developers.giphy.com).
    # Empty turns the search off; uploading a GIF still works.
    giphy_api_key: str = ""
    #: GIPHY's content rating ceiling: g, pg, pg-13 or r.
    giphy_rating: str = "pg-13"

    # --- Media ---
    media_root: Path = PROJECT_ROOT / "media"
    max_upload_mb: int = 25
    #: How long a posted photo is kept before it is deleted. Meta fetches the
    #: image by URL; this is slack for a fetch that lands after the publish
    #: call returned, not something any platform documents.
    post_media_delete_delay_seconds: int = 60

    # --- Scheduler ---
    misfire_grace_hours: int = 2
    scheduler_horizon_hours: int = 26
    scheduler_refill_hour: int = 3

    @field_validator("app_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"APP_TIMEZONE {value!r} is not a valid IANA name") from exc
        return value

    @field_validator("public_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("media_root")
    @classmethod
    def _absolute_media_root(cls, value: Path) -> Path:
        return value if value.is_absolute() else (PROJECT_ROOT / value).resolve()

    @property
    def tz(self) -> ZoneInfo:
        """Display timezone. Everything in the database is UTC."""
        return ZoneInfo(self.app_timezone)

    @property
    def media_is_public(self) -> bool:
        """Whether Meta's servers could fetch a file from PUBLIC_BASE_URL.

        Threads and Instagram take an image *URL* and fetch it themselves, so
        a localhost or private address is not a slow failure but a certain
        one -- better refused up front with a reason than sent to fail inside
        Meta with an opaque error.
        """
        parsed = urlsplit(self.public_base_url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host:
            return False
        if host == "localhost" or host.endswith((".local", ".internal", ".lan")):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return True  # a hostname; assume it resolves publicly

    @property
    def cookies_secure(self) -> bool:
        """Only mark the session cookie Secure when we're actually on HTTPS."""
        return self.public_base_url.startswith("https://")

    @property
    def generated_dir(self) -> Path:
        return self.media_root / "generated"

    @property
    def uploads_dir(self) -> Path:
        return self.media_root / "uploads"

    @property
    def author_images_dir(self) -> Path:
        return self.media_root / "authors"

    @property
    def library_dir(self) -> Path:
        # Not under uploads/: housekeeping prunes uploads no post refers to,
        # and a library photo is kept for reuse, not for one post.
        return self.media_root / "library"

    @property
    def meme_templates_dir(self) -> Path:
        # Where meme templates were kept before the library. Only read once,
        # at startup, to move them in (library.absorb_meme_templates).
        return self.media_root / "memes"

    def ensure_media_dirs(self) -> None:
        for directory in (
            self.media_root,
            self.generated_dir,
            self.uploads_dir,
            self.author_images_dir,
            self.library_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def missing_secrets(self) -> list[str]:
        """Names of secrets that must be set before the app can serve traffic."""
        missing = []
        if not self.credential_encryption_key:
            missing.append("CREDENTIAL_ENCRYPTION_KEY")
        if not self.session_secret:
            missing.append("SESSION_SECRET")
        if not self.admin_password_hash:
            missing.append("ADMIN_PASSWORD_HASH")
        return missing


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
