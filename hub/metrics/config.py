"""Settings, from the environment or a .env file in the working folder.

Same shape as the other two apps (pydantic-settings), so the operator edits an
env file and recreates the container. Names stay METRICS_DB_* as in
.env.example. Anything that changes at run time (the YouTube refresh token)
does not belong here; it will live in the database.
"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Metrics database. The password is its own field, never part of a URL,
    # where an @ or % in it would break the address (the posting app's lesson).
    metrics_db_host: str = "127.0.0.1"
    metrics_db_port: int = 3306
    metrics_db_user: str = "metrics"
    metrics_db_password: str = ""
    metrics_db_name: str = "cypher_metrics"

    # --- The posting app, pulled from over the internal network.
    posting_url: str = "http://posting-app:8080"
    #: Same value as METRICS_API_TOKEN in the posting app. Blank: pulling is off.
    posting_api_token: str = ""
    posting_timeout_seconds: float = 30.0
    posting_page_size: int = 500
    #: Posts and follower days are re-read over this window each run, because a
    #: post can later turn "removed" and a follower day is replaced in place.
    posting_reread_days: int = 45
    followers_reread_days: int = 7


@lru_cache
def get_settings() -> Settings:
    return Settings()
