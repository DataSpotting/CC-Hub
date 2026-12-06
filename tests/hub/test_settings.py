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


def test_metrics_presents_the_metrics_token_to_both_exports_never_the_curator_s_key(tmp_path, monkeypatch):
    for name in ("METRICS_API_TOKEN", "POSTING_API_TOKEN", "CURATOR_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env = _env(tmp_path, "CURATOR_API_TOKEN=curator-to-posting\nMETRICS_API_TOKEN=metrics-key\n")
    s = MetricsSettings(_env_file=env)
    assert s.posting_api_token == "metrics-key"
    assert s.curator_api_token == "metrics-key", "CURATOR_API_TOKEN is the curator's key to posting"
    # The curator itself still reads CURATOR_API_TOKEN as its key to the posting app.
    assert CuratorSettings(_env_file=env).curator_api_token == "curator-to-posting"


def test_metrics_settings_can_still_be_set_by_their_own_names():
    s = MetricsSettings(_env_file=None, posting_api_token="a", curator_api_token="b")
    assert (s.posting_api_token, s.curator_api_token) == ("a", "b")


def test_the_posting_app_writes_with_the_draft_model_and_scores_nothing(tmp_path, monkeypatch):
    for name in ("OLLAMA_MODEL", "DRAFT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    both = _env(tmp_path, "OLLAMA_MODEL=small-scorer\nDRAFT_MODEL=big-writer\n")
    assert PostingSettings(_env_file=both).writing_model == "big-writer"
    assert CuratorSettings(_env_file=both).ollama_model == "small-scorer"
    only = _env(tmp_path, "OLLAMA_MODEL=small-scorer\nDRAFT_MODEL=\n")
    assert PostingSettings(_env_file=only).writing_model == "small-scorer", "blank DRAFT_MODEL: the curator's rule"
