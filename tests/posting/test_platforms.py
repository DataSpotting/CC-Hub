"""Platform adapters: validation, dry-run fidelity and credential handling."""

from __future__ import annotations

import pytest
from PIL import Image

from app.models import ApiCredential
from app.security import encrypt_secret
from services.platforms import registry
from services.platforms.base import PlatformError, PlatformField, PostContent
from services.platforms.bluesky import BlueskyAdapter, count_graphemes
from services.platforms.dryrun import DryRunAdapter
from services.platforms.reddit import RedditAdapter


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "pic.png"
    Image.new("RGB", (100, 100), (10, 20, 30)).save(path)
    return path


# --- grapheme counting ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("hello", 5),
        ("café", 4),
        ("café", 4),  # combining acute
        ("\U0001F44D", 1),  # thumbs up
        ("\U0001F44D\U0001F3FD", 1),  # with skin tone
        ("\U0001F468‍\U0001F469‍\U0001F467‍\U0001F466", 1),  # ZWJ family
        ("\U0001F1FA\U0001F1F8", 1),  # flag
        ("a\U0001F44Db", 3),
    ],
)
def test_graphemes_are_counted_the_way_bluesky_counts_them(text, expected):
    """len() counts code points, so a family emoji reads as 7 and a flag as 2,
    which would reject posts that are actually within the limit."""
    assert count_graphemes(text) == expected


def test_emoji_heavy_text_is_not_over_counted():
    family = "\U0001F468‍\U0001F469‍\U0001F467‍\U0001F466"
    text = family * 100  # 100 graphemes, 700 code points
    adapter = BlueskyAdapter({})
    assert adapter.text_length(text) == 100
    assert len(text) == 700
    # Would be rejected if we counted code points.
    adapter.validate(PostContent(text=text))


# --- Bluesky validation ---


def test_bluesky_rejects_text_over_the_limit():
    adapter = BlueskyAdapter({})
    with pytest.raises(PlatformError) as caught:
        adapter.validate(PostContent(text="x" * 301))
    assert caught.value.invalid_content


def test_bluesky_accepts_text_at_the_limit():
    BlueskyAdapter({}).validate(PostContent(text="x" * 300))


def test_bluesky_rejects_a_fifth_image(image):
    adapter = BlueskyAdapter({})
    with pytest.raises(PlatformError, match="at most 4"):
        adapter.validate(PostContent(text="hi", image_paths=[image] * 5))


def test_bluesky_accepts_four_images(image):
    BlueskyAdapter({}).validate(PostContent(text="hi", image_paths=[image] * 4))


def test_link_facets_are_built_for_urls():
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(PostContent(text="see https://example.com now"))
    facets = builder.build_facets()
    assert len(facets) == 1
    assert facets[0].features[0].uri == "https://example.com"


def test_trailing_punctuation_is_not_part_of_the_link():
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(PostContent(text="go to https://example.com."))
    assert builder.build_facets()[0].features[0].uri == "https://example.com"


def test_plain_text_needs_no_facets():
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    assert isinstance(adapter._build_text(PostContent(text="no links")), str)


# --- Reddit validation ---


def test_reddit_requires_a_subreddit():
    adapter = RedditAdapter({})
    with pytest.raises(PlatformError, match="subreddit"):
        adapter.validate(PostContent(text="body", headline="Title"), {})


def test_reddit_requires_a_title():
    adapter = RedditAdapter({})
    with pytest.raises(PlatformError, match="title"):
        adapter.validate(PostContent(text="body"), {"subreddit": "test"})


def test_reddit_rejects_an_over_long_title():
    adapter = RedditAdapter({})
    with pytest.raises(PlatformError, match="300"):
        adapter.validate(
            PostContent(text="body", headline="T" * 301), {"subreddit": "test"}
        )


def test_reddit_accepts_a_valid_post():
    RedditAdapter({}).validate(
        PostContent(text="body", headline="Title"), {"subreddit": "test"}
    )


# --- shared validation ---


def test_an_empty_post_is_rejected():
    with pytest.raises(PlatformError, match="nothing to post"):
        BlueskyAdapter({}).validate(PostContent(text="   "))


def test_a_missing_image_file_is_rejected(tmp_path):
    from pathlib import Path

    with pytest.raises(PlatformError, match="not found"):
        BlueskyAdapter({}).validate(
            PostContent(text="hi", image_paths=[Path(tmp_path / "nope.png")])
        )


# --- dry run fidelity ---


async def test_dry_run_applies_the_wrapped_platforms_rules():
    """Regression: the first cut called PlatformAdapter.validate directly,
    which skipped subclass overrides -- so a Reddit post with no subreddit
    passed in dry run and would have failed live."""
    adapter = DryRunAdapter(RedditAdapter({}))
    with pytest.raises(PlatformError, match="subreddit"):
        await adapter.post(PostContent(text="body", headline="Title"), {})


async def test_dry_run_enforces_the_bluesky_limit():
    adapter = DryRunAdapter(BlueskyAdapter({}))
    with pytest.raises(PlatformError, match="limit is 300"):
        await adapter.post(PostContent(text="x" * 301))


async def test_dry_run_returns_a_fake_id_and_sends_nothing():
    adapter = DryRunAdapter(BlueskyAdapter({}))
    result = await adapter.post(PostContent(text="a valid post"))
    assert result.external_id.startswith("dryrun-")
    assert result.response["dry_run"] is True


async def test_dry_run_reports_itself_as_the_wrapped_platform():
    adapter = DryRunAdapter(RedditAdapter({}))
    assert adapter.name == "reddit"
    assert "dry run" in adapter.display_name.lower()


async def test_dry_run_verify_contacts_nothing():
    result = await DryRunAdapter(BlueskyAdapter({})).verify()
    assert result.ok


# --- registry ---


async def test_missing_credentials_fall_back_to_dry_run(session, monkeypatch):
    """A platform with nothing configured should show up as a labelled dry run
    rather than a cryptic failure."""
    monkeypatch.setattr(registry.settings, "dry_run", False)

    adapter = await registry.get_adapter(session, "bluesky")
    assert isinstance(adapter, DryRunAdapter)
    assert "no credentials" in adapter.reason


async def test_dry_run_setting_overrides_real_credentials(session, monkeypatch):
    monkeypatch.setattr(registry.settings, "dry_run", True)
    session.add(
        ApiCredential(
            platform="bluesky",
            other_config={"handle": "me.bsky.social"},
            access_token=encrypt_secret("app-pw"),
        )
    )
    await session.commit()

    adapter = await registry.get_adapter(session, "bluesky")
    assert isinstance(adapter, DryRunAdapter)


async def test_real_adapter_is_used_when_configured(session, monkeypatch):
    monkeypatch.setattr(registry.settings, "dry_run", False)
    session.add(
        ApiCredential(
            platform="bluesky",
            other_config={"handle": "me.bsky.social"},
            access_token=encrypt_secret("app-pw"),
        )
    )
    await session.commit()

    adapter = await registry.get_adapter(session, "bluesky")
    assert isinstance(adapter, BlueskyAdapter)
    assert not isinstance(adapter, DryRunAdapter)


async def test_credentials_are_decrypted_on_load(session):
    session.add(
        ApiCredential(
            platform="bluesky",
            other_config={"handle": "me.bsky.social"},
            access_token=encrypt_secret("the-app-password"),
        )
    )
    await session.commit()

    credentials = await registry.load_credentials(session, "bluesky")
    assert credentials["app_password"] == "the-app-password"
    assert credentials["handle"] == "me.bsky.social"


async def test_an_inactive_credential_row_is_ignored(session):
    session.add(
        ApiCredential(
            platform="bluesky",
            other_config={"handle": "me.bsky.social"},
            access_token=encrypt_secret("pw"),
            is_active=False,
        )
    )
    await session.commit()

    assert await registry.load_credentials(session, "bluesky") == {}


async def test_an_undecryptable_secret_is_treated_as_unset(session):
    """A rotated encryption key must not be mistaken for a usable credential."""
    session.add(
        ApiCredential(
            platform="bluesky",
            other_config={"handle": "me.bsky.social"},
            access_token="gAAAAABmthisIsNotValidCiphertext",
        )
    )
    await session.commit()

    credentials = await registry.load_credentials(session, "bluesky")
    assert "app_password" not in credentials
    assert not BlueskyAdapter(credentials).has_credentials()


def test_unknown_platforms_raise():
    with pytest.raises(ValueError):
        registry.adapter_class("myspace")


def test_reddit_secrets_map_to_distinct_columns():
    """Two secrets cannot share one column or the second would overwrite the
    first."""
    columns = registry.secret_column_map("reddit")
    assert len(set(columns.values())) == len(columns)


# --- secret column mapping ---


def test_every_adapter_secret_has_its_own_encrypted_column():
    """The credential table's columns are shared by all platforms, so two
    secrets mapped to one column means the second overwrites the first."""
    for platform, cls in registry.ADAPTERS.items():
        mapping = registry.secret_column_map(platform)
        secrets = [f.key for f in cls.credential_fields if f.secret]

        assert all(key in mapping for key in secrets), platform
        columns = [mapping[key] for key in secrets]
        assert len(set(columns)) == len(columns), platform
        assert set(columns) <= registry.SECRET_COLUMNS, platform


def test_an_adapter_with_unmapped_secrets_is_refused(monkeypatch):
    """Guards the landmine under every future platform: an unmapped secret
    used to fall back to access_token, so an adapter with two of them stored
    one working credential and silently lost the other."""

    class TwoSecrets(BlueskyAdapter):
        name = "imaginary"
        credential_fields = (
            PlatformField(key="one", label="One", secret=True),
            PlatformField(key="two", label="Two", secret=True),
        )

    monkeypatch.setitem(registry.ADAPTERS, "imaginary", TwoSecrets)

    with pytest.raises(RuntimeError, match="_SECRET_COLUMNS"):
        registry._check_secret_columns()


def test_two_secrets_sharing_one_column_is_refused(monkeypatch):
    class TwoSecrets(BlueskyAdapter):
        name = "imaginary"
        credential_fields = (
            PlatformField(key="one", label="One", secret=True),
            PlatformField(key="two", label="Two", secret=True),
        )

    monkeypatch.setitem(registry.ADAPTERS, "imaginary", TwoSecrets)
    monkeypatch.setitem(
        registry._SECRET_COLUMNS,
        "imaginary",
        {"one": "access_token", "two": "access_token"},
    )

    with pytest.raises(RuntimeError, match="overwrite"):
        registry._check_secret_columns()
