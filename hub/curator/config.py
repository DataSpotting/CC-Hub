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
    #: Which platforms' trending lists to keep, each shown apart from the rest:
    #: google, bluesky, mastodon, reddit, googlenews.
    trend_sources: str = "google,bluesky,mastodon,reddit,googlenews"
    #: Mastodon's trends are per server; this is the one asked.
    mastodon_instance: str = "mastodon.social"
    #: Subreddits whose hot posts are listed as a news / politics board.
    reddit_subreddits: str = "politics,news,worldnews"
    #: Local model that turns a trend into a vector, to find the same topic on
    #: several boards (`ollama pull nomic-embed-text`).
    embed_model: str = "nomic-embed-text"
    #: Cosine similarity at which two items from different boards are one topic.
    cross_match_threshold: float = 0.75
    #: A topic on this many boards gets the full trend boost (fewer, a lesser one).
    wide_trend_boards: int = 3
    #: Cosine similarity at which two outlets' headlines are one story, folded
    #: into the copy from the better-rated outlet (``curator.stories``). Tune it
    #: with ``python -m curator stories --dry-run``.
    story_match_threshold: float = 0.85
    #: Reddit refuses anonymous requests that do not say who is asking, in its
    #: own format: "<platform>:<app>:<version> (by /u/<name>)". Your Reddit name.
    reddit_user_agent_name: str = ""
    #: Only if Reddit ever grants an app: the app-only token flow is then used.
    reddit_client_id: str = ""
    reddit_client_secret: str = ""

    # --- Ollama ---
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    #: A cold model load on first request can take tens of seconds.
    ollama_timeout_seconds: float = 120.0
    #: Articles scored per cycle. With some 70 feeds a 4-hour cycle brings in
    #: well over a hundred; fewer than that and most age out unscored.
    score_batch_size: int = 100
    #: The model that writes drafts. Blank uses OLLAMA_MODEL. Drafting runs a
    #: handful of times a day, so it can be a bigger, slower model than scoring.
    draft_model: str = ""
    #: A scoring run keeps taking batches until nothing eligible is left. This
    #: stops it after so many minutes (0 = no limit); the next run carries on.
    score_max_minutes: int = 0

    # --- Schedule (inside `serve`) ---
    collect_interval_minutes: int = 240
    run_jobs_in_server: bool = True

    # --- Housekeeping ---
    #: Ordinary articles only: copies, recommendations and lasting stories have
    #: their own windows in ``housekeeping``.
    prune_after_days: int = 10

    # --- Drafting posts ---
    #: Articles scoring at least this (0-100) get a draft post.
    suggest_threshold: float = 65.0
    drafts_per_cycle: int = 10

    # --- Posting through the droplet ---
    #: The posting app's public address, e.g. https://posts.example.com.
    droplet_url: str = ""
    #: Same value as CURATOR_API_TOKEN in the posting app's .env.
    curator_api_token: str = ""
    #: Ping the droplet, wait this long, then post. The droplet never sleeps,
    #: but after a long idle spell its first request is the slow one --
    #: database connections and TLS re-established -- and the ping also
    #: confirms it is up before a post is handed over.
    droplet_wake_seconds: float = 10.0
    droplet_timeout_seconds: float = 30.0
    #: Where approved posts go unless a draft says otherwise.
    post_platforms: str = "bluesky,mastodon,facebook,threads"
    #: Platforms whose link goes in the first comment rather than the post.
    link_in_comment_platforms: str = "facebook,threads"
    #: Platforms whose link goes in a preview card attached to the post,
    #: costing no characters -- where the droplet says it can (Bluesky).
    link_card_platforms: str = "bluesky"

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

    @field_validator("ollama_url", "droplet_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.app_timezone)

    @property
    def trend_feeds(self) -> list[str]:
        return _names(self.trend_sources)

    @property
    def subreddits(self) -> list[str]:
        return [n for n in _names(self.reddit_subreddits) if n.replace("_", "").isalnum()]

    @property
    def default_platforms(self) -> list[str]:
        return _names(self.post_platforms)

    @property
    def comment_link_platforms(self) -> set[str]:
        return set(_names(self.link_in_comment_platforms))

    @property
    def card_link_platforms(self) -> set[str]:
        return set(_names(self.link_card_platforms))

    @property
    def posting_configured(self) -> bool:
        return bool(self.droplet_url.strip() and self.curator_api_token.strip())

    @property
    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.curator_db_path.as_posix()}"


def _names(raw: str) -> list[str]:
    seen: list[str] = []
    for part in (raw or "").split(","):
        name = part.strip().lower()
        if name and name not in seen:
            seen.append(name)
    return seen


@lru_cache
def get_settings() -> CuratorSettings:
    return CuratorSettings()
