"""Settings, from the environment or a .env file in the working folder.

Same shape as the other two apps (pydantic-settings), so the operator edits an
env file and recreates the container. Anything that changes at run time (the YouTube refresh token)
does not belong here; it will live in the database.
"""
from __future__ import annotations

import re
from datetime import time
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: The repository root: the hub has one env file there, read by all three parts.
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    # populate_by_name: the two tokens below are read from the env under another name, and the
    # code and tests still set them by their own.
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore",
                                      populate_by_name=True)

    #: The operator's time zone is Central (CST/CDT), America/Chicago -- the
    #: curator already uses it and the posting app is meant to. Not a fixed
    #: UTC-6, which would be an hour out for half the year. Storage is naive
    #: UTC; this decides only which local day a reading belongs to and when the
    #: daily pull runs.
    app_timezone: str = "America/Chicago"
    log_level: str = "INFO"
    #: Local time of the daily pull, "HH:MM". After the posting app's own daily
    #: pass (03:00 local, which takes the readings that are due).
    pull_time: str = "05:00"
    #: After a failed pull, try again this often until one succeeds.
    pull_retry_minutes: int = 60

    # --- Database. The hub's one PostgreSQL database, the same DATABASE_URL as the
    # posting app and the curator; the metrics tables are in a schema of their own
    # (hub/metrics/schema.py says why). The tests give each test its own schema.
    database_url: str = "postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub"
    metrics_db_schema: str = "metrics"

    # --- YouTube. Blank turns the YouTube pull off. The refresh token comes from
    # scripts/youtube_auth.py (run once on your own computer); treat all three
    # like passwords.
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    youtube_refresh_token: str = ""
    #: Days re-read on every pull: the Analytics API revises recent days.
    youtube_reread_days: int = 14
    #: Videos per Analytics request. Google accepted 200 in the probe; stay under it.
    youtube_batch_size: int = 100
    #: Rows asked for per page of an Analytics report.
    youtube_page_size: int = 200
    #: Videos whose traffic sources, referrers, search terms and retention are
    #: fetched per run. Each costs a few requests; the rest wait for the next day.
    youtube_detail_max: int = 60
    #: How far back the first YouTube comment read goes; later runs read only what is newer.
    youtube_comments_first_days: int = 365
    #: Most pages of 100 comment threads a run (50 quota units at most).
    youtube_comment_pages: int = 50

    # --- The posting part, pulled over HTTP until phase 4 reads its tables directly. In the hub
    # that is the process itself, on uvicorn's own port inside the container.
    posting_url: str = "http://127.0.0.1:8080"
    #: The posting app's METRICS_API_TOKEN, which in the hub's one env file is simply that.
    #: POSTING_API_TOKEN still works. Blank: pulling is off.
    posting_api_token: str = Field("", validation_alias=AliasChoices("METRICS_API_TOKEN", "POSTING_API_TOKEN"))
    posting_timeout_seconds: float = 30.0
    posting_page_size: int = 500
    #: Posts and follower days are re-read over this window each run, because a
    #: post can later turn "removed" and a follower day is replaced in place.
    posting_reread_days: int = 45
    followers_reread_days: int = 7
    #: Comments are read again at each of a post's checkpoints, the last at 30 days.
    comments_reread_days: int = 35

    # --- The curator part, likewise: the process itself, under its mount prefix.
    curator_url: str = "http://127.0.0.1:8080/curator"
    #: The curator's METRICS_API_TOKEN. Never read as CURATOR_API_TOKEN: in the hub's one env file
    #: that is the curator's key to the posting app, a different token. Blank: pulling is off.
    curator_api_token: str = Field("", validation_alias=AliasChoices("METRICS_API_TOKEN"))
    curator_timeout_seconds: float = 30.0

    # --- The dashboard (``python -m hub.metrics.web``). Made by
    # ``scripts/dashboard_setup.py`` (run on the server); the page will not start without the first two.
    #: scrypt hash of the dashboard password, ``scrypt:n:r:p:salt:hash`` (hub.metrics.auth).
    metrics_password_hash: str = ""
    #: Signs the login cookie. A new one logs every browser out.
    metrics_session_secret: str = ""
    #: Encrypts the keys saved on the admin page (a Fernet key). Without it the
    #: admin page can show them but not save them, and only metrics.env's are used.
    metrics_secret_key: str = ""
    #: Host:port the page may be reached as besides localhost, comma-separated,
    #: matched whole as the browser sends it, e.g. 192.168.1.208:8002.
    metrics_allowed_hosts: str = ""
    web_host: str = "127.0.0.1"
    web_port: int = 8002
    #: The other two parts, linked from the header (blank hides the link): in the hub, the
    #: same site, posting at the root and the curator under /curator.
    posting_app_url: str = "/"
    curator_app_url: str = "/curator"

    @field_validator("app_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"APP_TIMEZONE {value!r} is not a valid IANA name") from exc
        return value

    @field_validator("metrics_db_schema")
    @classmethod
    def _valid_schema(cls, value: str) -> str:
        from .schema import valid_name

        return valid_name(value)

    @field_validator("pull_time")
    @classmethod
    def _valid_pull_time(cls, value: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value.strip()):
            raise ValueError("PULL_TIME must be HH:MM, 24-hour")
        return value.strip()

    @property
    def youtube_configured(self) -> bool:
        return not self.youtube_missing

    @property
    def youtube_missing(self) -> list[str]:
        """Names of the YouTube settings that are blank."""
        wanted = {"YOUTUBE_CLIENT_ID": self.youtube_client_id, "YOUTUBE_CLIENT_SECRET": self.youtube_client_secret,
                  "YOUTUBE_REFRESH_TOKEN": self.youtube_refresh_token}
        return [name for name, value in wanted.items() if not value.strip()]

    @property
    def allowed_hosts(self) -> set[str]:
        return {h.strip().lower() for h in self.metrics_allowed_hosts.split(",") if h.strip()}

    def web_problems(self) -> list[str]:
        """Why the dashboard must not start: it is reachable from the home network, so never without a login."""
        from .auth import valid_hash

        problems = []
        if not valid_hash(self.metrics_password_hash):
            problems.append("METRICS_PASSWORD_HASH is blank or not a hash; set it with `sudo python3 scripts/dashboard_setup.py /srv/stacks/metrics/metrics.env`.")
        if len(self.metrics_session_secret.strip()) < 32:
            problems.append("METRICS_SESSION_SECRET is blank or shorter than 32 characters; scripts/dashboard_setup.py makes one.")
        return problems

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.app_timezone)

    @property
    def pull_at(self) -> time:
        hour, minute = self.pull_time.split(":")
        return time(int(hour), int(minute))


@lru_cache
def get_settings() -> Settings:
    return Settings()
