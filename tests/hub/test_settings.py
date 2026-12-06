"""The hub's one env file: a name the parts share means the same thing in each."""
from hub.curator.config import CuratorSettings
from hub.metrics.config import Settings as MetricsSettings
from hub.posting.config import PROJECT_ROOT
from hub.posting.config import Settings as PostingSettings


def _env(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text)
    return path


def test_all_three_read_the_one_file_at_the_repository_root():
    for cls in (PostingSettings, CuratorSettings, MetricsSettings):
        assert cls.model_config["env_file"] == PROJECT_ROOT / ".env", cls


#: Settings the parts' HTTP calls to each other needed, gone with phase 4's direct calls.
RETIRED = ("METRICS_API_TOKEN", "POSTING_API_TOKEN", "CURATOR_API_TOKEN", "CURATOR_ORIGIN",
           "DROPLET_URL", "DROPLET_PUBLIC_URL", "DROPLET_WAKE_SECONDS", "POSTING_URL", "CURATOR_URL")


def test_an_env_file_from_before_the_direct_calls_still_loads(tmp_path, monkeypatch):
    for name in RETIRED:
        monkeypatch.delenv(name, raising=False)
    env = _env(tmp_path, "".join(f"{name}=old-value\n" for name in RETIRED))
    for cls in (PostingSettings, CuratorSettings, MetricsSettings):
        settings = cls(_env_file=env)
        assert "old-value" not in settings.model_dump_json(), cls


def test_the_posting_app_writes_with_the_draft_model_and_scores_nothing(tmp_path, monkeypatch):
    for name in ("OLLAMA_MODEL", "DRAFT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    both = _env(tmp_path, "OLLAMA_MODEL=small-scorer\nDRAFT_MODEL=big-writer\n")
    assert PostingSettings(_env_file=both).writing_model == "big-writer"
    assert CuratorSettings(_env_file=both).ollama_model == "small-scorer"
    only = _env(tmp_path, "OLLAMA_MODEL=small-scorer\nDRAFT_MODEL=\n")
    assert PostingSettings(_env_file=only).writing_model == "small-scorer", "blank DRAFT_MODEL: the curator's rule"


def test_every_part_puts_the_database_password_into_the_url(tmp_path, monkeypatch):
    """The deploy keeps the password out of DATABASE_URL (an @ or % in it would break the
    URL); a part that ignored DATABASE_PASSWORD would connect without one and be refused."""
    for name in ("DATABASE_URL", "DATABASE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    env = _env(tmp_path, "DATABASE_URL=postgresql+asyncpg://hub@postgres:5432/hub\n"
                         "DATABASE_PASSWORD=p@ss%word\n")
    for cls in (PostingSettings, CuratorSettings, MetricsSettings):
        assert cls(_env_file=env).database_url == (
            "postgresql+asyncpg://hub:p%40ss%25word@postgres:5432/hub"), cls
