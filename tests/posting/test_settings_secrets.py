"""Secrets with characters a shell or a URL would read as syntax.

The operator's passwords have special characters. Compose expanded the $-parts
of the Argon2 hash away, and an @ or % in the database password broke the URL.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy.engine import make_url

from hub.posting.config import Settings
from hub.posting.security import hash_password

ROOT = Path(__file__).resolve().parents[2]
URL_WITHOUT_PASSWORD = "mysql+asyncmy://smp@mysql:3306/social_media_posting"
AWKWARD = "p@ss$w%41rd/x?y#z:q \\'\"!&*"


def settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_database_password_survives_every_url_character():
    s = settings(database_url=URL_WITHOUT_PASSWORD, database_password=AWKWARD)
    url = make_url(s.database_url)
    assert url.password == AWKWARD
    assert (url.username, url.host, url.port, url.database) == (
        "smp", "mysql", 3306, "social_media_posting"
    )
    # The scheduler's lock name reads the database name off the end of the URL.
    assert s.database_url.rsplit("/", 1)[-1] == "social_media_posting"


def test_database_password_replaces_one_in_the_url():
    s = settings(
        database_url="mysql+asyncmy://smp:old@mysql:3306/social_media_posting",
        database_password="new@one",
    )
    assert make_url(s.database_url).password == "new@one"


def test_no_database_password_leaves_the_url_alone():
    url = "mysql+asyncmy://smp:devpass@127.0.0.1:3307/social_media_posting"
    assert settings(database_url=url, database_password="").database_url == url


def test_an_escaped_url_still_loads_in_alembic():
    # migrations/env.py doubles every % for alembic's ConfigParser.
    url = settings(database_url=URL_WITHOUT_PASSWORD, database_password=AWKWARD).database_url
    config = Config()
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    assert config.get_main_option("sqlalchemy.url") == url


@pytest.mark.parametrize("wrap", ["{}", "'{}'", '"{}"', "  '{}'  ", "{}\n"])
def test_quotes_left_from_an_env_file_come_off_the_hash(wrap):
    real = hash_password("pw")
    s = settings(admin_password_hash=wrap.format(real))
    assert s.admin_password_hash == real
    assert s.admin_hash_problem() is None


def test_unmatched_quote_is_not_removed():
    assert settings(admin_password_hash="'$argon2id$x").admin_password_hash == "'$argon2id$x"


def test_a_hash_compose_mangled_is_reported_without_echoing_it():
    # What Compose made of an unquoted hash: $argon2id, $v and $m gone.
    mangled = "=19=65536,t=3,p=4secretish"
    problem = settings(admin_password_hash=mangled).admin_hash_problem()
    assert problem and "format: raw" in problem
    assert "secretish" not in problem


def test_an_empty_hash_is_left_to_the_missing_secrets_check():
    s = settings(admin_password_hash="")
    assert s.admin_hash_problem() is None
    assert "ADMIN_PASSWORD_HASH" in s.missing_secrets()


@pytest.mark.parametrize("name", ["compose.yaml", "compose.restore-test.yaml"])
def test_every_env_file_is_read_literally(name):
    text = (ROOT / "legacy" / "posting" / "deploy" / "docker" / name).read_text()
    blocks = re.findall(r"env_file:\n((?:\s+-.*\n|\s+\w+:.*\n)+)", text)
    assert blocks, f"{name} has no env_file"
    for block in blocks:
        assert "format: raw" in block, f"{name}: an env_file without format: raw"
