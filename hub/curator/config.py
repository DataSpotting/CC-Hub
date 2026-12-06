"""Curator settings, loaded from ``curator/.env``.

Separate from the posting app's ``app.config`` on purpose: this runs on a
different machine, with different secrets, and must not need that app's.
"""

from __future__ import annotations

import re
from datetime import time
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CURATOR_ROOT = Path(__file__).resolve().parent


class CuratorSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=CURATOR_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Storage ---
    #: Where the database, photos (``media``) and downloaded rating files
    #: (``ratings``) live. Unset: the database's folder, as before it existed.
    curator_data_dir: Path | None = None
    # A path, not a URL: the operator edits this on Windows, where a
    # sqlite:/// URL with backslashes is an easy thing to get wrong.
    #: Unset: ``curator.db`` in the data folder, else ``curator/data``.
    curator_db_path: Path | None = None

    # --- Web UI ---
    # Localhost unless a password is set: ``serve_problems`` refuses anything
    # wider without one, since the page would be open to the whole network.
    curator_host: str = "127.0.0.1"
    curator_port: int = 8001
    #: Exact Host values ("192.168.1.208:8001") answered besides the local ones.
    #: Only with a password: they are how the page is reached from elsewhere.
    curator_allowed_hosts: str = ""
    #: From ``python -m hub.curator hash-password``. Blank: no login, localhost only.
    curator_password_hash: str = ""
    #: Signs the login cookie. Changing it logs every browser out.
    curator_session_secret: str = ""
    app_timezone: str = "America/Chicago"
    log_level: str = "INFO"

    # --- Sources ---
    newsapi_key: str = ""
    #: NewsAPI's free Developer plan allows 100 requests a day.
    newsapi_daily_budget: int = 100
    google_trends_geo: str = "US"
    #: Which platforms' trending lists to keep, each shown apart from the rest:
    #: google, bluesky, mastodon, googlenews.
    trend_sources: str = "google,bluesky,mastodon,googlenews"
    #: Mastodon's trends are per server; this is the one asked.
    mastodon_instance: str = "mastodon.social"
    #: Places whose Google News local section is a board on the Local tab
    #: (comma-separated, as Google names them: "Austin"). Blank for none.
    google_news_local: str = "Austin"
    #: Local model that turns a trend into a vector, to find the same topic on
    #: several boards (`ollama pull nomic-embed-text`).
    embed_model: str = "nomic-embed-text"
    #: Cosine similarity at which two items from different boards are one topic.
    cross_match_threshold: float = 0.75
    #: A topic on this many boards gets the full trend boost (fewer, a lesser one).
    wide_trend_boards: int = 3
    #: Cosine similarity at which two outlets' headlines are one story, folded
    #: into the copy from the better-rated outlet (``curator.stories``). Tune it
    #: with ``python -m hub.curator stories --dry-run``.
    story_match_threshold: float = 0.85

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
    #: "07:00-12:00" in APP_TIMEZONE: the only hours the schedule asks Ollama
    #: for anything but drafts, so the PC running it can be off the rest of the
    #: day (``curator.window``). Blank: any time, as before.
    score_window: str = ""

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
    #: 0 turns the draft stage off: no model is asked.
    drafts_per_cycle: int = 10

    # --- Posting through the droplet ---
    #: Where this app reaches the posting app's API: hand-offs, status, /health.
    #: May be an internal address (http://posting-app:8080 inside Docker).
    droplet_url: str = ""
    #: The address a browser opens it at: Compose links, and the origin a
    #: picture handed back from its popup must come from. Blank: DROPLET_URL.
    droplet_public_url: str = ""
    #: Same value as CURATOR_API_TOKEN in the posting app's .env.
    curator_api_token: str = ""
    #: The metrics app's own token for this app's read-only export (``curator/export.py``); the same
    #: value goes in the metrics app's admin page or ``CURATOR_API_TOKEN`` there. Blank: export off.
    #: Never the posting app's ``CURATOR_API_TOKEN``, which is this app's key to the posting app.
    metrics_api_token: str = ""
    #: Where the PC serves its newsletter digests (``curator/email_feed.py``), e.g.
    #: http://192.168.1.77:8765. Blank turns email items off. The token is this
    #: feed's own: never the login, ``CURATOR_API_TOKEN`` or ``METRICS_API_TOKEN``.
    email_feed_url: str = ""
    email_feed_token: str = ""
    #: The PC's page reader (``pagereader/``), e.g. http://192.168.1.77:11435: a real
    #: Chrome there reads an article for a summary when a site refuses this app or
    #: sends too little (``curator/pcreader.py``). Blank: never asked. The token is
    #: the reader's own, the same value as READER_TOKEN on the PC.
    reader_url: str = ""
    reader_token: str = ""
    #: The PC's topic names the curator does not have, and the curator topic each
    #: stands in for: "Their Name=Our Topic, Another=Ours". Blank: only an exact
    #: name sets a topic, and anything else leaves the item without one.
    email_topic_map: str = ""
    #: Times of day ("07:00, 07:30, 20:30, 21:00", in APP_TIMEZONE) the schedule
    #: pulls the PC's digests, instead of with every collection. The PC's feed is
    #: only up for a while after its morning and evening digest runs, so these
    #: sit just after them; a second time covers a slow run, and a pull twice
    #: stores nothing twice. Blank: pulled with every collection, as before.
    email_pull_times: str = ""
    #: Pages (of 50) pulled per run; the rest wait for the next one.
    email_max_pages: int = 10
    #: The metrics app's dashboard (CC-CypherMetrics, e.g. http://192.168.1.208:8002), linked from
    #: the header beside the posting app (``droplet_public_url``). Blank hides the link.
    metrics_url: str = ""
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

    @field_validator("curator_db_path", "curator_data_dir")
    @classmethod
    def _absolute_path(cls, value: Path | None) -> Path | None:
        if value is None or not str(value).strip():
            return None
        return value if value.is_absolute() else (CURATOR_ROOT / value).resolve()

    @model_validator(mode="after")
    def _storage_paths(self) -> CuratorSettings:
        # Each follows the other when unset, so one setting moves both and an
        # existing .env with only CURATOR_DB_PATH keeps its photos beside it.
        if self.curator_db_path is None:
            self.curator_db_path = (self.curator_data_dir or CURATOR_ROOT / "data") / "curator.db"
        if self.curator_data_dir is None:
            self.curator_data_dir = self.curator_db_path.parent
        return self

    @field_validator("ollama_url", "droplet_url", "droplet_public_url", "metrics_url", "reader_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("score_window")
    @classmethod
    def _valid_window(cls, value: str) -> str:
        parse_window(value)
        return value.strip()

    @field_validator("email_pull_times")
    @classmethod
    def _valid_pull_times(cls, value: str) -> str:
        parse_pull_times(value)
        return value.strip()

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.app_timezone)

    @property
    def trend_feeds(self) -> list[str]:
        return _names(self.trend_sources)

    @property
    def local_places(self) -> list[str]:
        """As written, not lowercased: the name goes into Google's address and the label."""
        seen: list[str] = []
        for part in (self.google_news_local or "").split(","):
            place = " ".join(part.split())
            # A place with no letters or digits would have an empty board key.
            if re.search(r"[A-Za-z0-9]", place) and place.lower() not in {p.lower() for p in seen}:
                seen.append(place)
        return seen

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
    def droplet_public(self) -> str:
        return self.droplet_public_url or self.droplet_url

    @property
    def score_window_times(self) -> tuple[time, time] | None:
        return parse_window(self.score_window)

    @property
    def email_pull_at(self) -> list[time] | None:
        return parse_pull_times(self.email_pull_times)

    @property
    def login_enabled(self) -> bool:
        return bool(self.curator_password_hash.strip())

    @property
    def allowed_hosts(self) -> set[str]:
        return {h.strip().lower() for h in self.curator_allowed_hosts.split(",") if h.strip()}

    def serve_problems(self) -> list[str]:
        """Why ``serve`` must not start with these settings.

        Checked when serving, not on loading: ``hash-password`` has to run with
        the very settings that are missing a hash.
        """
        from hub.curator.auth import valid_hash

        problems = []
        if self.login_enabled:
            if not valid_hash(self.curator_password_hash.strip()):
                problems.append("CURATOR_PASSWORD_HASH is not one made by "
                                "`python -m hub.curator hash-password`.")
            if len(self.curator_session_secret.strip()) < 32:
                problems.append("CURATOR_SESSION_SECRET must be at least 32 characters; "
                                "`python -m hub.curator hash-password` prints one.")
        else:
            if self.allowed_hosts:
                problems.append("CURATOR_ALLOWED_HOSTS opens the page to other machines, "
                                "so it needs a login: set CURATOR_PASSWORD_HASH and "
                                "CURATOR_SESSION_SECRET (`python -m hub.curator hash-password`).")
            if self.curator_host.strip().lower() not in ("127.0.0.1", "localhost", "::1"):
                problems.append(f"CURATOR_HOST={self.curator_host} listens beyond this computer, "
                                "so it needs a login: set CURATOR_PASSWORD_HASH and "
                                "CURATOR_SESSION_SECRET (`python -m hub.curator hash-password`).")
        feed_token = self.email_feed_token.strip()
        if feed_token and feed_token in (self.curator_api_token.strip(), self.metrics_api_token.strip()):
            problems.append("EMAIL_FEED_TOKEN must be its own secret: it is the same as "
                            "CURATOR_API_TOKEN or METRICS_API_TOKEN.")
        for host in self.allowed_hosts:
            if not re.fullmatch(r"[a-z0-9.\-]+:\d{1,5}|\[[0-9a-f:.]+\]:\d{1,5}", host):
                problems.append(f"CURATOR_ALLOWED_HOSTS entry {host!r} must be host:port, "
                                "exactly as the browser's address bar has it.")
        return problems

    @property
    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.curator_db_path.as_posix()}"


_WINDOW = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-\u2013\u2014]\s*(\d{1,2}):(\d{2})\s*$")


def parse_window(raw: str | None) -> tuple[time, time] | None:
    """"07:00-12:00" -> (07:00, 12:00); blank -> None. An end before the
    start runs past midnight. Raises ValueError for anything else."""
    if not (raw or "").strip():
        return None
    match = _WINDOW.match(raw)
    if not match:
        raise ValueError(f"SCORE_WINDOW {raw!r} must look like 07:00-12:00")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if h1 > 23 or h2 > 24 or m1 > 59 or m2 > 59 or (h2 == 24 and m2):
        raise ValueError(f"SCORE_WINDOW {raw!r} is not a time of day")
    start, end = time(h1, m1), time(0, 0) if h2 == 24 else time(h2, m2)
    if start == end:
        raise ValueError(f"SCORE_WINDOW {raw!r} starts and ends at the same time; "
                         "leave it blank to score at any hour")
    return start, end


def parse_pull_times(raw: str | None) -> list[time] | None:
    """"07:00, 20:30" -> [07:00, 20:30], earliest first; blank -> None.
    Raises ValueError for anything else."""
    if not (raw or "").strip():
        return None
    found: set[time] = set()
    for part in raw.split(","):
        match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", part)
        if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
            raise ValueError(f"EMAIL_PULL_TIMES entry {part.strip()!r} must look like 07:30")
        found.add(time(int(match.group(1)), int(match.group(2))))
    return sorted(found)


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
