"""Curator settings, loaded from ``curator/.env``.

Separate from the posting app's ``app.config`` on purpose: this runs on a
different machine, with different secrets, and must not need that app's.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CURATOR_ROOT = Path(__file__).resolve().parent


class CuratorSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=CURATOR_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Storage ---
    # A path, not a URL: the operator edits this on Windows, where a
    # sqlite:/// URL with backslashes is an easy thing to get wrong.
    curator_db_path: Path = CURATOR_ROOT / "data" / "curator.db"

    # --- Web UI ---
    # Localhost only. Phase 1 has no login, so binding anywhere else would
    # publish the rating page to the whole network.
    curator_host: str = "127.0.0.1"
    curator_port: int = 8001
    app_timezone: str = "America/Chicago"
    log_level: str = "INFO"

    # --- Sources ---
    newsapi_key: str = ""
    #: NewsAPI's free Developer plan allows 100 requests a day.
    newsapi_daily_budget: int = 100
    google_trends_geo: str = "US"

    # --- Ollama ---
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    #: A cold model load on first request can take tens of seconds.
    ollama_timeout_seconds: float = 120.0
    score_batch_size: int = 25

    # --- Schedule (inside `serve`) ---
    collect_interval_minutes: int = 60
    run_jobs_in_server: bool = True

    # --- Housekeeping ---
    prune_after_days: int = 60

    # --- Phase 2: posting through the droplet (not used yet) ---
    droplet_url: str = ""
    curator_api_token: str = ""

    @field_validator("app_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"APP_TIMEZONE {value!r} is not a valid IANA name") from exc
        return value

    @field_validator("curator_db_path")
    @classmethod
    def _absolute_db_path(cls, value: Path) -> Path:
        return value if value.is_absolute() else (CURATOR_ROOT / value).resolve()

    @field_validator("ollama_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.app_timezone)

    @property
    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.curator_db_path.as_posix()}"


@lru_cache
def get_settings() -> CuratorSettings:
    return CuratorSettings()
