"""Application settings, loaded from the environment / .env file."""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

# The repository root: where .env and media/ live, as they did before the
# posting app moved into hub/posting/.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
# The posting package itself, which carries its templates/ and static/.
PACKAGE_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Database ---
    database_url: str = "postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub"
    #: The database password on its own, put into DATABASE_URL here with the
    #: URL's own escaping. Typed into the URL itself, an @ ends the password
    #: and a % starts an escape, so a password with either fails to connect.
    #: Empty keeps whatever password DATABASE_URL carries.
    database_password: str = ""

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
    # Failed logins allowed from every address together within the same window.
    # The per-address limit alone let a guesser with many addresses go on for
    # ever; this caps them all, at the cost that such a guesser can keep the
    # login shut for everyone while it lasts -- a lockout beats a guessed password.
    login_max_attempts_overall: int = 30
    #: Addresses the hub answers on besides localhost, exactly as the browser's address bar
    #: shows them, port included and comma-separated (192.168.1.208:8001). Matched whole by
    #: ``hub.core.guard``: anything else is refused, as the curator page refused it.
    allowed_hosts: str = ""
    # Bearer token the news curator (a separate program on the operator's PC)
    # sends to hand over approved posts. Empty turns that API off entirely.
    curator_api_token: str = ""
    #: Bearer token for the metrics app (CC-CypherMetrics), which pulls readings
    #: from /api/export/*. Not the curator's: empty keeps that API switched off.
    metrics_api_token: str = ""
    #: The news curator page's origin (e.g. http://127.0.0.1:8001). Only when set does
    #: Compose, opened from the curator, send a finished meme or card back to it.
    curator_origin: str = ""
    #: The metrics app's dashboard (CC-CypherMetrics, e.g. http://192.168.1.208:8002), linked from
    #: the header with the curator (``curator_origin``). Blank hides the link. Both answer only on
    #: the home network and WireGuard.
    metrics_url: str = ""

    # Key for the GIF search on Compose (GIPHY, free from developers.giphy.com).
    # Empty turns the search off; uploading a GIF still works.
    giphy_api_key: str = ""
    #: GIPHY's content rating ceiling: g, pg, pg-13 or r.
    giphy_rating: str = "pg-13"

    #: Ollama on the operator's PC (http://192.168.1.77:11434), for A/B wording and meme ideas.
    #: Only asked when a button is pressed; blank hides those buttons. The model is the one picked
    #: first on the page; any model Ollama lists can be chosen there.
    ollama_url: str = ""
    ollama_model: str = ""
    #: The model that writes (A/B wording, meme ideas, summaries), as the curator's drafts use
    #: it: one env file now, where OLLAMA_MODEL is the curator's *scoring* model. Blank falls
    #: back to OLLAMA_MODEL, the same rule as the curator's.
    draft_model: str = ""
    #: Connecting gets a short timeout -- a PC that is off never refuses, it just does not
    #: answer -- and only the answer itself the long one.
    ollama_connect_seconds: float = 8.0
    ollama_timeout_seconds: float = 120.0
    #: The PC's page reader (the curator's ``pagereader/``), e.g. http://192.168.1.77:11435:
    #: a real Chrome there reads an article for "Summarise this link" when a site refuses
    #: this app or sends too little (``services/page_reader.py``). Blank: never asked.
    #: The token is the reader's own, READER_TOKEN on the PC.
    reader_url: str = ""
    reader_token: str = ""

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

    @field_validator("admin_password_hash")
    @classmethod
    def _unquote_hash(cls, value: str) -> str:
        # An Argon2 hash never contains quotes or spaces, so a pair around it
        # can only be left over from quoting it in an env file -- which a
        # literal (format: raw) env file passes through as part of the value.
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1].strip()
        return value

    @model_validator(mode="after")
    def _tokens_differ(self) -> Settings:
        if self.metrics_api_token and self.metrics_api_token == self.curator_api_token:
            raise ValueError("METRICS_API_TOKEN must differ from CURATOR_API_TOKEN")
        return self

    @model_validator(mode="after")
    def _apply_database_password(self) -> Settings:
        if self.database_password:
            url = make_url(self.database_url).set(password=self.database_password)
            self.database_url = url.render_as_string(hide_password=False)
        return self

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
    def allowed_host_set(self) -> set[str]:
        return {h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip()}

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

    @property
    def writing_model(self) -> str:
        return self.draft_model.strip() or self.ollama_model.strip()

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

    def admin_hash_problem(self) -> str | None:
        """Why ADMIN_PASSWORD_HASH cannot be a usable hash, or None.

        A damaged hash is not an error anywhere else: every login just fails
        as a wrong password. The usual damage is Docker Compose expanding the
        hash's $argon2id, $v and $m parts away as if they were variables.
        """
        value = self.admin_password_hash
        if not value or value.startswith("$argon2"):
            return None
        return (
            # Not quoted back: a password pasted here by mistake would be logged.
            "ADMIN_PASSWORD_HASH does not look like an Argon2 hash: it should "
            "start with $argon2id$. If its $-parts are missing, something "
            "expanded them as variables -- in Docker, the env file needs "
            "`format: raw` (deploy/docker/compose.yaml). Otherwise make a new "
            "one with scripts/gen_secrets.py."
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
