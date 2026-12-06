"""Platform adapters: validation, dry-run fidelity and credential handling."""

from __future__ import annotations

import json

import httpx
import pytest
from PIL import Image

from hub.posting.models import ApiCredential
from hub.posting.security import encrypt_secret
from hub.posting.services.platforms import mastodon, registry
from hub.posting.services.platforms.base import PlatformError, PlatformField, PostContent
from hub.posting.services.platforms.bluesky import BlueskyAdapter, count_graphemes
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.services.platforms.reddit import RedditAdapter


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


def test_hashtags_get_a_tag_facet():
    """A bare '#word' is just four characters to Bluesky until a tag facet
    is attached to that span -- without one it posts but is not a real,
    searchable hashtag."""
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(PostContent(text="big news #announcement today"))
    facets = builder.build_facets()
    assert len(facets) == 1
    assert facets[0].features[0].tag == "announcement"


def test_a_word_containing_a_hash_is_not_a_tag():
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(PostContent(text="the price is c#sharp today"))
    assert isinstance(builder, str)


def test_several_hashtags_each_get_their_own_facet():
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(PostContent(text="#one #two #three"))
    tags = [f.features[0].tag for f in builder.build_facets()]
    assert tags == ["one", "two", "three"]


def test_a_link_and_a_hashtag_both_get_facets_in_one_post():
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(
        PostContent(text="see https://example.com #announcement")
    )
    facets = builder.build_facets()
    assert len(facets) == 2
    assert facets[0].features[0].uri == "https://example.com"
    assert facets[1].features[0].tag == "announcement"


def test_a_url_fragment_is_not_mistaken_for_a_hashtag():
    """.../page#section has a '#' not preceded by a word character, exactly
    what the tag pattern looks for -- the link's own span has to win."""
    adapter = BlueskyAdapter({"handle": "a", "app_password": "b"})
    builder = adapter._build_text(
        PostContent(text="see https://example.com/page#section now")
    )
    facets = builder.build_facets()
    assert len(facets) == 1
    assert facets[0].features[0].uri == "https://example.com/page#section"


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


# --- error classification ---
#
# These flags are what posting_service reads to decide whether to retry, so
# getting them wrong costs either a post that was never sent (a transient
# failure given up on) or three doomed attempts and 85 minutes of backoff
# against a rejection that will never change.


def _bluesky_error(status: int, name: str, detail: str = "nope"):
    """A real atproto exception, built the way the library builds one."""
    from atproto_client.exceptions import RequestErrorBase
    from atproto_client.models.common import XrpcError
    from atproto_client.request import Response

    return RequestErrorBase(
        Response(
            success=False,
            status_code=status,
            content=XrpcError(error=name, message=detail),
            headers={},
        )
    )


def test_a_rate_limited_post_is_retried():
    """A rate limit is the whole reason the backoff exists."""
    error = BlueskyAdapter._classify(
        _bluesky_error(429, "RateLimitExceeded"), "Bluesky rejected the post"
    )
    assert error.rate_limited is True
    assert error.retryable is True
    assert error.log_status == "rate_limited"
    assert error.http_status == 429


def test_a_rejected_record_is_not_retried():
    """The server has judged the content; sending it again changes nothing."""
    error = BlueskyAdapter._classify(
        _bluesky_error(
            400, "InvalidRequest", "Record/text must not be longer than 300 graphemes"
        ),
        "Bluesky rejected the post",
    )
    assert error.retryable is False
    assert error.invalid_content is True
    assert error.log_status == "invalid_content"


def test_bad_credentials_are_not_retried():
    error = BlueskyAdapter._classify(
        _bluesky_error(401, "AuthenticationRequired", "Invalid identifier or password"),
        "Bluesky login failed",
    )
    assert error.retryable is False
    assert "app password" in error.message


def test_a_server_error_is_retried():
    error = BlueskyAdapter._classify(
        _bluesky_error(502, "InternalServerError"), "Bluesky rejected the post"
    )
    assert error.retryable is True
    assert error.rate_limited is False
    assert error.invalid_content is False


def test_a_timeout_with_no_response_is_retried():
    """InvokeTimeoutError carries no response and str()s to the empty string."""
    from atproto_client.exceptions import InvokeTimeoutError

    error = BlueskyAdapter._classify(
        InvokeTimeoutError(), "Bluesky rejected the post"
    )
    assert error.retryable is True
    assert error.http_status is None
    assert error.message.strip() != "Bluesky rejected the post:"
    assert "InvokeTimeoutError" in error.message


def test_the_logged_message_names_the_error_not_the_response_repr():
    """str() on these exceptions is the repr of the whole Response object."""
    error = BlueskyAdapter._classify(
        _bluesky_error(400, "InvalidRequest", "Record/text is too long"),
        "Bluesky rejected the post",
    )
    assert "Record/text is too long" in error.message
    assert "InvalidRequest" in error.message
    assert "Response(success=" not in error.message
    assert "headers=" not in error.message


def test_both_adapters_agree_on_what_a_rate_limit_means():
    """Two adapters disagreeing on identical semantics is how one of them is
    wrong without anyone noticing."""
    import typing as t

    from asyncprawcore.exceptions import TooManyRequests

    class _FakeResponse:
        status = 429
        headers: t.ClassVar[dict[str, str]] = {}

        def json(self):
            return {}

        @property
        def text(self):
            return ""

    bluesky = BlueskyAdapter._classify(
        _bluesky_error(429, "RateLimitExceeded"), "Bluesky rejected the post"
    )
    reddit = RedditAdapter._classify(TooManyRequests(_FakeResponse()))

    assert (bluesky.retryable, bluesky.rate_limited) == (True, True)
    assert (reddit.retryable, reddit.rate_limited) == (True, True)
    assert bluesky.log_status == reddit.log_status == "rate_limited"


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


# --- Mastodon ---


def mastodon_client(monkeypatch, handler):
    """Point the adapter at a MockTransport, keeping the real request path.

    Everything the adapter builds -- URLs, multipart bodies, the idempotency
    header -- is exercised; only the socket is replaced.
    """
    def fake_build_client(base_url, token):
        return httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(mastodon, "build_client", fake_build_client)


def mastodon_adapter(**overrides):
    credentials = {
        "instance_url": "https://example.social",
        "access_token": "secret-token",
    }
    credentials.update(overrides)
    return MastodonAdapter(credentials)


STATUS_OK = {
    "id": "110321",
    "url": "https://example.social/@tester/110321",
}


def test_mastodon_counts_a_link_as_twenty_three_characters():
    """Mastodon's own rule. Counting with len() would reject posts the server
    would accept."""
    adapter = mastodon_adapter()
    long_url = "https://example.com/" + "a" * 200

    assert adapter.text_length(long_url) == 23
    assert adapter.text_length(f"Read this: {long_url}") == len("Read this: ") + 23


def test_mastodon_counts_only_the_local_part_of_a_remote_mention():
    adapter = mastodon_adapter()
    assert adapter.text_length("@someone@a-very-long-instance.example") == len("@someone")


def test_an_instance_character_limit_overrides_the_default():
    assert mastodon_adapter().max_text_length == 500
    assert mastodon_adapter(max_characters="5000").max_text_length == 5000
    # The class attribute stays put, because Compose reads it for the counter.
    assert MastodonAdapter.max_text_length == 500


def test_an_unparseable_character_limit_falls_back_to_the_default():
    assert mastodon_adapter(max_characters="lots").max_text_length == 500


def test_mastodon_rejects_more_than_four_images(image):
    with pytest.raises(PlatformError) as caught:
        mastodon_adapter().validate(PostContent(text="hi", image_paths=[image] * 5))
    assert caught.value.invalid_content


def test_mastodon_rejects_an_unknown_visibility():
    with pytest.raises(PlatformError) as caught:
        mastodon_adapter().validate(PostContent(text="hi"), {"visibility": "secret"})
    assert caught.value.invalid_content


def test_mastodon_accepts_its_real_visibilities():
    for visibility in ("public", "unlisted", "private", "direct"):
        mastodon_adapter().validate(PostContent(text="hi"), {"visibility": visibility})


async def test_mastodon_verify_reports_the_account_and_instance_limit(monkeypatch):
    def handler(request):
        if request.url.path == "/api/v1/accounts/verify_credentials":
            return httpx.Response(
                200, json={"acct": "tester", "followers_count": 42}
            )
        if request.url.path == "/api/v2/instance":
            return httpx.Response(
                200, json={"configuration": {"statuses": {"max_characters": 5000}}}
            )
        return httpx.Response(404)

    mastodon_client(monkeypatch, handler)
    result = await mastodon_adapter().verify()

    assert result.ok
    assert result.account == "tester"
    assert "@tester" in result.detail
    assert "42 followers" in result.detail
    assert "5000 characters" in result.detail


async def test_mastodon_verify_falls_back_to_the_v1_instance_endpoint(monkeypatch):
    """Pleroma, Akkoma and older servers only have the v1 endpoint."""
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/api/v1/accounts/verify_credentials":
            return httpx.Response(200, json={"acct": "tester"})
        if request.url.path == "/api/v2/instance":
            return httpx.Response(404)
        if request.url.path == "/api/v1/instance":
            return httpx.Response(
                200, json={"configuration": {"statuses": {"max_characters": 500}}}
            )
        return httpx.Response(404)

    mastodon_client(monkeypatch, handler)
    result = await mastodon_adapter().verify()

    assert result.ok
    assert "/api/v2/instance" in seen and "/api/v1/instance" in seen


async def test_mastodon_verify_reports_a_bad_token(monkeypatch):
    mastodon_client(
        monkeypatch,
        lambda request: httpx.Response(401, json={"error": "The access token is invalid"}),
    )
    result = await mastodon_adapter().verify()

    assert not result.ok
    assert "credentials" in result.detail


async def test_mastodon_verify_without_credentials_does_not_raise():
    result = await MastodonAdapter({}).verify()
    assert not result.ok


async def test_mastodon_posts_text(monkeypatch):
    sent = {}

    def handler(request):
        sent["path"] = request.url.path
        sent["body"] = json.loads(request.content)
        sent["idempotency"] = request.headers.get("idempotency-key")
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    result = await mastodon_adapter().post(PostContent(text="Hello fediverse."))

    assert sent["path"] == "/api/v1/statuses"
    assert sent["body"] == {"status": "Hello fediverse.", "visibility": "public"}
    assert sent["idempotency"]
    assert result.external_id == "110321"
    assert result.url == "https://example.social/@tester/110321"


async def test_mastodon_sends_visibility_and_content_warning(monkeypatch):
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    await mastodon_adapter().post(
        PostContent(text="Spoilers."),
        {"visibility": "unlisted", "spoiler_text": "Book three"},
    )

    assert sent["visibility"] == "unlisted"
    assert sent["spoiler_text"] == "Book three"


async def test_mastodon_appends_a_link_to_the_text(monkeypatch):
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    await mastodon_adapter().post(
        PostContent(text="Worth reading.", link="https://example.com/piece")
    )

    assert sent["status"].endswith("https://example.com/piece")


async def test_the_idempotency_key_is_stable_for_the_same_content(monkeypatch):
    """A random key per call would protect against nothing. The point is that
    a retry after a lost response lands on the same key."""
    keys = []

    def handler(request):
        keys.append(request.headers.get("idempotency-key"))
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    adapter = mastodon_adapter()
    await adapter.post(PostContent(text="Same words."))
    await adapter.post(PostContent(text="Same words."))
    await adapter.post(PostContent(text="Different words."))

    assert keys[0] == keys[1]
    assert keys[2] != keys[0]


async def test_mastodon_uploads_images_and_attaches_them(monkeypatch, image):
    sent = {}

    def handler(request):
        if request.url.path == "/api/v2/media":
            sent["uploaded"] = True
            sent["alt_in_body"] = b"A test picture" in request.content
            return httpx.Response(200, json={"id": "77"})
        sent["body"] = json.loads(request.content)
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    await mastodon_adapter().post(
        PostContent(text="Look", image_paths=[image], image_alt="A test picture")
    )

    assert sent["uploaded"]
    assert sent["alt_in_body"], "alt text was not sent with the upload"
    assert sent["body"]["media_ids"] == ["77"]


async def test_mastodon_waits_for_an_image_that_is_still_processing(
    monkeypatch, image
):
    """A large upload returns 202, and attaching it before the server has
    finished can be rejected."""
    monkeypatch.setattr(mastodon, "MEDIA_POLL_SECONDS", 0)
    calls = {"checks": 0}

    def handler(request):
        if request.url.path == "/api/v2/media":
            return httpx.Response(202, json={"id": "77"})
        if request.url.path == "/api/v1/media/77":
            calls["checks"] += 1
            return httpx.Response(206 if calls["checks"] < 3 else 200, json={"id": "77"})
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    await mastodon_adapter().post(PostContent(text="Look", image_paths=[image]))

    assert calls["checks"] == 3


async def test_mastodon_gives_up_on_an_image_stuck_in_processing(monkeypatch, image):
    monkeypatch.setattr(mastodon, "MEDIA_POLL_SECONDS", 0)
    monkeypatch.setattr(mastodon, "MEDIA_POLL_ATTEMPTS", 2)

    def handler(request):
        if request.url.path == "/api/v2/media":
            return httpx.Response(202, json={"id": "77"})
        return httpx.Response(206, json={"id": "77"})

    mastodon_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await mastodon_adapter().post(PostContent(text="Look", image_paths=[image]))

    assert caught.value.retryable


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        # Rate limiting is both: record it as such, and try again later.
        (429, {"rate_limited", "retryable"}),
        # The request itself is wrong, so repeating it cannot help.
        (422, {"invalid_content"}),
        (401, set()),
        (403, set()),
        (500, {"retryable"}),
        (503, {"retryable"}),
    ],
)
async def test_mastodon_maps_http_errors_onto_the_retry_flags(
    monkeypatch, status, expected
):
    """The retry logic reads these flags: get them wrong and a permanent
    failure is retried three times, or a transient one never is."""
    mastodon_client(
        monkeypatch, lambda request: httpx.Response(status, json={"error": "nope"})
    )

    with pytest.raises(PlatformError) as caught:
        await mastodon_adapter().post(PostContent(text="hi"))

    error = caught.value
    assert error.http_status == status
    for name in ("rate_limited", "invalid_content", "retryable"):
        assert getattr(error, name) is (name in expected), name


async def test_a_network_failure_is_retryable(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no route to host")

    mastodon_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await mastodon_adapter().post(PostContent(text="hi"))

    assert caught.value.retryable
    assert not caught.value.invalid_content


async def test_mastodon_does_not_post_when_validation_fails(monkeypatch):
    """validate() runs before any request, so an over-long post costs nothing."""
    called = False

    def handler(request):
        nonlocal called
        called = True
        return httpx.Response(200, json=STATUS_OK)

    mastodon_client(monkeypatch, handler)
    with pytest.raises(PlatformError):
        await mastodon_adapter().post(PostContent(text="x" * 501))

    assert not called


def test_an_instance_url_without_a_scheme_is_accepted():
    adapter = mastodon_adapter(instance_url="example.social")
    assert adapter._base_url() == "https://example.social"


@pytest.mark.parametrize("platform", sorted(registry.ADAPTERS))
def test_every_platforms_secrets_map_to_distinct_columns(platform):
    """Two secrets cannot share one column or the second overwrites the first.

    Checked for every adapter, not just Reddit: _column_for falls back to
    "access_token", so a new platform that declares two secrets and forgets to
    map them both is silently broken.
    """
    cls = registry.ADAPTERS[platform]
    secrets = [f.key for f in cls.credential_fields if f.secret]
    columns = [registry._column_for(platform, key) for key in secrets]

    assert len(set(columns)) == len(columns), f"{platform} reuses a column: {columns}"


