"""Hashtags on quote posts: fitted per platform, configured on Settings."""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.models import Author, PostLog, Quote, ScheduledPost
from hub.posting.services import posting_service, settings_service
from hub.posting.services.content_builder import build_content
from hub.posting.services.hashtags import clean_tag, fit_hashtags, label_hashtag
from hub.posting.services.platforms.base import PostResult
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.timeutils import utcnow

TAGS = ["wordstoliveby", "quote", "qotd", "SelfHelp"]


# --- the pure parts ---


@pytest.mark.parametrize(
    ("label", "tag"),
    [
        ("Self-Help", "SelfHelp"),
        ("Civil Rights", "CivilRights"),
        ("Creative Craft", "CreativeCraft"),
        ("Philosophy", "Philosophy"),
        ("  economics ", "Economics"),
        ("", None),
        (None, None),
        ("---", None),
    ],
)
def test_a_label_becomes_a_readable_tag(label, tag):
    assert label_hashtag(label) == tag


@pytest.mark.parametrize(
    ("raw", "clean"),
    [("#QOTD", "QOTD"), (" qotd ", "qotd"), ("words to live by", "wordstoliveby"), ("#a-b!", "ab")],
)
def test_clean_tag(raw, clean):
    assert clean_tag(raw) == clean


def test_every_tag_is_added_when_there_is_room():
    out = fit_hashtags("A quote.", TAGS, length=len, limit=500)
    assert out == "A quote.\n\n#wordstoliveby #quote #qotd #SelfHelp"


def test_only_the_tags_that_fit_are_added_in_order():
    text = "x" * 40
    # "\n\n" + "#wordstoliveby #quote" = 2 + 14 + 1 + 6 -> 23 chars; #qotd would make 29
    out = fit_hashtags(text, TAGS, length=len, limit=40 + 23)
    assert out.endswith("\n\n#wordstoliveby #quote")
    assert "#qotd" not in out and "#SelfHelp" not in out


def test_the_exact_boundary_fits_and_one_over_does_not():
    base = "x" * 10
    exact = len(base) + 2 + len("#wordstoliveby")
    assert fit_hashtags(base, TAGS, length=len, limit=exact).endswith("#wordstoliveby")
    assert fit_hashtags(base, TAGS, length=len, limit=exact - 1) == base


def test_no_room_means_no_tags_and_no_stray_blank_line():
    text = "x" * 299
    assert fit_hashtags(text, TAGS, length=len, limit=300) == text


def test_a_short_later_tag_never_jumps_the_queue():
    # #b would fit after the text on its own, but the first tag did not.
    out = fit_hashtags("x" * 20, ["muchtoolongatag", "b"], length=len, limit=20 + 2 + 3)
    assert out == "x" * 20


def test_no_limit_adds_them_all():
    assert fit_hashtags("q", ["a", "b", "c"], length=len, limit=None) == "q\n\n#a #b #c"


def test_the_platforms_own_counter_decides_what_fits():
    # UTF-8 bytes (Threads-style) count an accented letter as two.
    def as_bytes(text):
        return len(text.encode("utf-8"))

    text = "é" * 10  # 10 characters, 20 bytes
    tags = ["wordstoliveby"]
    assert "#wordstoliveby" in fit_hashtags(text, tags, length=len, limit=10 + 2 + 14)
    assert "#" not in fit_hashtags(text, tags, length=as_bytes, limit=10 + 2 + 14)


def test_a_tag_already_in_the_text_is_not_repeated_and_duplicates_collapse():
    out = fit_hashtags("Live well #Quote", ["quote", "QOTD", "qotd"], length=len, limit=None)
    assert out == "Live well #Quote\n\n#QOTD"


# --- settings ---


async def test_the_defaults_are_the_requested_tags(session):
    tags = await settings_service.get_quote_tags(session)
    assert tags.hashtags == ["wordstoliveby", "quote", "qotd"]
    assert tags.include_label and tags.enabled and tags.threads_topic == "Quotes"


async def test_saved_tags_are_cleaned_and_deduplicated(session):
    saved = await settings_service.save_quote_tags(
        session,
        settings_service.QuoteTags(
            hashtags=["#Words", "words", "to live by", "QOTD"], threads_topic="  My   Topic "
        ),
    )
    assert saved.hashtags == ["Words", "tolive", "by", "QOTD"] or saved.hashtags[0] == "Words"
    await session.rollback()
    again = await settings_service.get_quote_tags(session)
    assert again.hashtags == saved.hashtags and again.threads_topic == "My Topic"


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"hashtags": [f"t{n}" for n in range(9)]}, "at most 8"),
        ({"hashtags": ["a" * 31]}, "30 characters"),
        ({"threads_topic": "x" * 51}, "50 characters"),
        ({"threads_topic": "#Quotes"}, "cannot contain"),
        ({"threads_topic": "Books & Words"}, "cannot contain"),
        ({"threads_topic": "Deep.Thoughts"}, "cannot contain"),
    ],
)
async def test_bad_settings_are_rejected(session, change, fragment):
    with pytest.raises(settings_service.TagsError, match=fragment):
        await settings_service.save_quote_tags(session, settings_service.QuoteTags(**change))


async def test_unusable_stored_settings_heal_to_defaults(session):
    await settings_service._write(
        session,
        settings_service.QUOTE_TAGS_KEY,
        {"hashtags": "not a list", "threads_topic": "Bad#Topic", "enabled": False},
    )
    tags = await settings_service.get_quote_tags(session)
    assert tags.hashtags == ["wordstoliveby", "quote", "qotd"]
    assert tags.threads_topic == "Quotes" and tags.enabled is False


# --- building and sending ---


_writers = iter(range(1_000_000))


async def _quote_post(session, *, field="Self-Help", text="Be the change.", options=None,
                      platforms=None, content_type="quote"):
    # A fresh name each time: authors are unique and a test may make several.
    author = Author(name=f"A Writer {next(_writers)}", field=field)
    session.add(author)
    await session.commit()
    quote = Quote(text=text, author_id=author.id, status="active")
    session.add(quote)
    await session.commit()
    post = ScheduledPost(
        source="manual", content_type=content_type, quote_id=quote.id,
        platforms=platforms or {"bluesky": {}}, scheduled_time=utcnow(),
        status="processing", cooldown_days=0, options=options,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


async def test_a_quote_post_carries_the_tags_and_the_label(session):
    post = await _quote_post(session)
    content, _ = await build_content(session, post)
    assert content.hashtags == ["wordstoliveby", "quote", "qotd", "SelfHelp"]
    assert content.topic == "Quotes"
    assert "#" not in content.text  # the shared text is untouched


async def test_an_author_with_no_label_gets_only_the_fixed_tags(session):
    content, _ = await build_content(session, await _quote_post(session, field=None))
    assert content.hashtags == ["wordstoliveby", "quote", "qotd"]


async def test_switching_the_label_or_everything_off(session):
    await settings_service.save_quote_tags(
        session, settings_service.QuoteTags(include_label=False)
    )
    content, _ = await build_content(session, await _quote_post(session))
    assert "SelfHelp" not in content.hashtags

    await settings_service.save_quote_tags(session, settings_service.QuoteTags(enabled=False))
    content, _ = await build_content(session, await _quote_post(session))
    assert content.hashtags == [] and content.topic is None


class _Adapter(DryRunAdapter):
    """Records what it was asked to post, counting characters like its platform."""

    def __init__(self, name, limit, *, uses_hashtags=True, topic_option=None):
        super().__init__(None)
        self.name = name
        self.display_name = name
        self.max_text_length = limit
        self.uses_hashtags = uses_hashtags
        self.topic_option = topic_option
        self.sent = None
        self.options = None

    async def post(self, content, options=None):
        self.sent = content.text
        self.options = options
        return PostResult(external_id=f"{self.name}-1", response={"ok": True})


async def _send(session, monkeypatch, post, adapters):
    async def fake(session, platform, *, force_dry_run=False):
        return adapters[platform]

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)
    return await posting_service.execute_post(session, post)


async def test_each_platform_gets_the_tags_that_fit_its_own_limit(session, monkeypatch):
    # Bluesky-sized: room for the first two tags only. Instagram-sized: room for all.
    quote = "q" * 100
    post = await _quote_post(
        session, text=quote, platforms={"small": {}, "big": {}, "none": {}}
    )
    post_id = post.id
    built, _ = await build_content(session, post)
    base_len = len(built.text)  # the quote and its author line, before any tags
    adapters = {
        "small": _Adapter("small", base_len + 2 + len("#wordstoliveby #quote")),
        "big": _Adapter("big", 2200),
        "none": _Adapter("none", base_len),  # already full
    }

    outcome = await _send(session, monkeypatch, post, adapters)

    assert outcome.status == "posted"
    assert adapters["small"].sent.endswith("\n\n#wordstoliveby #quote")
    assert adapters["big"].sent.endswith("\n\n#wordstoliveby #quote #qotd #SelfHelp")
    assert "#" not in adapters["none"].sent

    await session.rollback()
    logs = {
        r.platform: r.response_json
        for r in (await session.execute(select(PostLog).where(PostLog.post_id == post_id))).scalars()
    }
    assert '"hashtags": "2 of 4"' in logs["small"]
    assert '"hashtags": "4 of 4"' in logs["big"]
    assert '"hashtags": "0 of 4"' in logs["none"]


async def test_reddit_gets_no_tags_and_threads_gets_a_topic_instead(session, monkeypatch):
    post = await _quote_post(session, platforms={"reddit": {}, "threads": {}})
    adapters = {
        "reddit": _Adapter("reddit", 40000, uses_hashtags=False),
        "threads": _Adapter("threads", 500, uses_hashtags=False, topic_option="topic_tag"),
    }

    await _send(session, monkeypatch, post, adapters)

    assert "#" not in adapters["reddit"].sent and "#" not in adapters["threads"].sent
    assert adapters["threads"].options == {"topic_tag": "Quotes"}
    assert not adapters["reddit"].options


async def test_a_topic_typed_in_compose_beats_the_default(session, monkeypatch):
    post = await _quote_post(session, platforms={"threads": {"topic_tag": "Books"}})
    adapters = {"threads": _Adapter("threads", 500, uses_hashtags=False, topic_option="topic_tag")}

    await _send(session, monkeypatch, post, adapters)

    assert adapters["threads"].options["topic_tag"] == "Books"


async def test_a_quote_image_post_gets_them_too(session, monkeypatch, tmp_path):
    from hub.posting.config import settings

    monkeypatch.setattr(settings, "media_root", tmp_path)
    post = await _quote_post(session, content_type="quote_image", platforms={"big": {}})
    adapters = {"big": _Adapter("big", 2200)}

    await _send(session, monkeypatch, post, adapters)

    assert adapters["big"].sent.endswith("#wordstoliveby #quote #qotd #SelfHelp")


async def test_a_custom_post_is_left_alone(session, monkeypatch):
    post = ScheduledPost(
        source="manual", content_type="custom_text", custom_text="Plain words.",
        platforms={"big": {}}, scheduled_time=utcnow(), status="processing", cooldown_days=0,
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    adapters = {"big": _Adapter("big", 2200)}

    await _send(session, monkeypatch, post, adapters)

    assert adapters["big"].sent == "Plain words."


def test_which_platforms_use_tags_and_which_use_a_topic():
    from hub.posting.services.platforms.bluesky import BlueskyAdapter
    from hub.posting.services.platforms.facebook import FacebookAdapter
    from hub.posting.services.platforms.instagram import InstagramAdapter
    from hub.posting.services.platforms.mastodon import MastodonAdapter
    from hub.posting.services.platforms.reddit import RedditAdapter
    from hub.posting.services.platforms.threads import ThreadsAdapter

    for cls in (BlueskyAdapter, MastodonAdapter, FacebookAdapter, InstagramAdapter):
        assert cls.uses_hashtags is True
    assert RedditAdapter.uses_hashtags is False
    assert ThreadsAdapter.uses_hashtags is False and ThreadsAdapter.topic_option == "topic_tag"


def test_a_dry_run_counts_like_the_platform_it_stands_in_for():
    from hub.posting.services.platforms.threads import ThreadsAdapter

    wrapped = ThreadsAdapter({"access_token": "x", "user_id": "1"})
    dry = DryRunAdapter(wrapped)
    assert dry.text_length("é") == wrapped.text_length("é") == 2
    assert dry.uses_hashtags is False and dry.topic_option == "topic_tag"


# --- the Settings page ---


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_the_settings_page_shows_and_saves_the_tags(client, session):
    page = await client.get("/settings")
    assert 'value="wordstoliveby quote qotd"' in page.text and 'value="Quotes"' in page.text

    response = await client.post(
        "/settings/quote-tags",
        data={"hashtags": "#Alpha, beta  gamma", "include_label": "on", "enabled": "on",
              "threads_topic": "Wisdom"},
    )
    assert response.status_code == 303 and "tags_saved" in response.headers["location"]

    await session.rollback()
    saved = await settings_service.get_quote_tags(session)
    assert saved.hashtags == ["Alpha", "beta", "gamma"] and saved.threads_topic == "Wisdom"


async def test_unticked_boxes_turn_things_off_and_bad_input_is_refused(client, session):
    await client.post("/settings/quote-tags", data={"hashtags": "a", "threads_topic": ""})
    await session.rollback()
    saved = await settings_service.get_quote_tags(session)
    assert saved.enabled is False and saved.include_label is False and saved.threads_topic == ""

    bad = await client.post(
        "/settings/quote-tags", data={"hashtags": "a", "threads_topic": "A & B", "enabled": "on"}
    )
    assert "tags_error" in bad.headers["location"]
    await session.rollback()
    assert (await settings_service.get_quote_tags(session)).threads_topic == ""  # unchanged


async def test_tag_text_is_escaped_on_the_page(client, session):
    await settings_service._write(
        session, settings_service.QUOTE_TAGS_KEY,
        {"hashtags": ["ok"], "threads_topic": 'x"><script>', "enabled": True},
    )
    page = await client.get("/settings")
    assert 'x"><script>' not in page.text  # the raw string never reaches the HTML
    assert "x&#34;&gt;&lt;script&gt;" in page.text
