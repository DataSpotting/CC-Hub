"""Adapters: what is retried, what may already be live, and what is never lost.

Each test here pins a way a post could go out twice, go nowhere while logged as
sent, or be retried three times for an error that can never clear.
"""

from __future__ import annotations

import json

import httpx
import pytest

from hub.posting.models import Author, Quote
from hub.posting.services import hashtags, posting_service, quote_service
from hub.posting.services.platforms import (
    bluesky,
    facebook,
    mastodon,
    meta_graph,
    registry,
    threads,
)
from hub.posting.services.platforms.base import PlatformError, PostContent
from hub.posting.services.platforms.bluesky import BlueskyAdapter
from hub.posting.services.platforms.facebook import FacebookAdapter
from hub.posting.services.platforms.mastodon import MastodonAdapter
from hub.posting.services.platforms.reddit import RedditAdapter
from hub.posting.services.platforms.threads import ThreadsAdapter


def _client(monkeypatch, module, handler, base):
    monkeypatch.setattr(
        module, "build_client",
        lambda: httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(handler)),
    )


def _page() -> FacebookAdapter:
    return FacebookAdapter({"page_id": "1122", "page_access_token": "page-token"})


# --- #6: a publish whose answer was lost is not sent again ------------------------


@pytest.mark.parametrize("lost", [httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.ReadError])
async def test_facebook_does_not_retry_a_post_whose_answer_was_lost(monkeypatch, lost):
    def handler(request):
        raise lost("gone quiet", request=request)

    _client(monkeypatch, facebook, handler, facebook.API_BASE)
    with pytest.raises(PlatformError) as caught:
        await _page().post(PostContent(text="Hello."))
    assert not caught.value.retryable
    assert "may have been published" in caught.value.message


async def test_facebook_still_retries_when_it_never_connected(monkeypatch):
    def handler(request):
        raise httpx.ConnectTimeout("no route", request=request)

    _client(monkeypatch, facebook, handler, facebook.API_BASE)
    with pytest.raises(PlatformError) as caught:
        await _page().post(PostContent(text="Hello."))
    assert caught.value.retryable


async def test_facebook_does_not_retry_a_yes_it_cannot_read(monkeypatch):
    _client(monkeypatch, facebook, lambda r: httpx.Response(200, text="<html>ok</html>"), facebook.API_BASE)
    with pytest.raises(PlatformError) as caught:
        await _page().post(PostContent(text="Hello."))
    assert not caught.value.retryable


@pytest.fixture
def threads_fast(monkeypatch):
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(threads, "PUBLISH_RETRY_SECONDS", 0)


@pytest.mark.parametrize(("step", "retried"), [("/threads_publish", False), ("/threads", True)])
async def test_threads_retries_a_lost_container_but_not_a_lost_publish(monkeypatch, threads_fast, step, retried):
    """Creating a container publishes nothing; the publish call does."""

    def handler(request):
        if request.url.path.endswith(step) and request.method == "POST":
            raise httpx.ReadTimeout("slow", request=request)
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "container-1"})
        if request.method == "GET" and "status" in request.url.params.get("fields", ""):
            return httpx.Response(200, json={"status": "FINISHED"})
        return httpx.Response(200, json={"id": "post-9"})

    _client(monkeypatch, threads, handler, threads.HOST)
    with pytest.raises(PlatformError) as caught:
        await ThreadsAdapter({"access_token": "t"}).post(PostContent(text="A thought."))
    assert caught.value.retryable is retried


def _atproto_failure(cause: Exception):
    from atproto_client.exceptions import InvokeTimeoutError, NetworkError

    kind = InvokeTimeoutError if isinstance(cause, httpx.TimeoutException) else NetworkError
    try:
        try:
            raise cause
        except Exception as inner:
            raise kind from inner
    except Exception as exc:
        return exc


@pytest.mark.parametrize(
    ("cause", "retried"),
    [
        (httpx.ReadTimeout("slow"), False),
        (httpx.ReadError("reset"), False),
        (httpx.ConnectTimeout("no route"), True),
        (httpx.ConnectError("refused"), True),
    ],
)
def test_bluesky_tells_a_lost_answer_from_no_connection(cause, retried):
    error = BlueskyAdapter({})._send_failed(_atproto_failure(cause), "post", "Bluesky rejected the post")
    assert error.retryable is retried


def test_bluesky_does_not_retry_a_dropped_connection_atproto_does_not_map():
    error = BlueskyAdapter({})._send_failed(httpx.RemoteProtocolError("closed"), "post", "x")
    assert not error.retryable


# --- #13: one Bluesky login per post ---------------------------------------------


async def test_bluesky_logs_in_once_for_a_post_and_its_replies(monkeypatch):
    import atproto

    logins = []

    class FakeClient:
        def __init__(self, base_url=None):
            self.request = self

        async def login(self, handle, password):
            logins.append(handle)
            return type("Profile", (), {"handle": handle})()

        async def close(self):
            logins.append("closed")

    monkeypatch.setattr(atproto, "AsyncClient", FakeClient)
    adapter = BlueskyAdapter({"handle": "me.bsky.social", "app_password": "x"})
    first = await adapter._client()
    second = await adapter._client()
    assert first is second and logins == ["me.bsky.social"]
    await adapter.close()
    assert logins[-1] == "closed"
    await adapter._client()
    assert logins.count("me.bsky.social") == 2, "a closed adapter logs in again"


# --- #14: a card never fails a post -----------------------------------------------


async def test_a_malformed_card_image_address_is_no_card_image():
    assert await bluesky.fetch_thumbnail("https://x.example:notaport/i.jpg") is None


async def test_a_preview_service_that_hands_back_junk_still_gives_a_card():
    def handler(request):
        raise httpx.InvalidURL("bad")

    card = await bluesky.fetch_link_card("https://example.com/a", "Title", httpx.MockTransport(handler))
    assert card.title == "Title"


def test_bluesky_refuses_text_over_its_byte_cap():
    with pytest.raises(PlatformError) as caught:
        BlueskyAdapter({}).validate(PostContent(text="👨‍👩‍👧‍👦" * 130))  # 130 graphemes, 3250 bytes
    assert caught.value.invalid_content


# --- #4: Mastodon's idempotency key ------------------------------------------------


async def test_two_photo_posts_with_the_same_caption_are_two_posts(monkeypatch, tmp_path):
    keys = []

    def handler(request):
        if request.url.path == "/api/v2/media":
            return httpx.Response(200, json={"id": "m1"})
        keys.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, json={"id": str(len(keys)), "url": "u"})

    monkeypatch.setattr(
        mastodon, "build_client",
        lambda base_url, token: httpx.AsyncClient(base_url=base_url, transport=httpx.MockTransport(handler)),
    )
    adapter = MastodonAdapter({"instance_url": "https://example.social", "access_token": "t"})
    photos = []
    for name in ("post-1.jpg", "post-2.jpg"):
        path = tmp_path / name
        path.write_bytes(b"\xff\xd8 not really a jpeg")
        photos.append(path)
    for photo in photos:
        await adapter.post(PostContent(text="", image_paths=[photo]))
    await adapter.post(PostContent(text="", image_paths=[photos[0]]))  # a retry of the first

    assert keys[0] != keys[1], "Mastodon would drop the second post as a repeat"
    assert keys[0] == keys[2], "a retry must keep its key"


async def test_mastodon_does_not_retry_a_yes_it_cannot_read(monkeypatch):
    monkeypatch.setattr(
        mastodon, "build_client",
        lambda base_url, token: httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(lambda r: httpx.Response(200, text="oops"))
        ),
    )
    adapter = MastodonAdapter({"instance_url": "https://example.social", "access_token": "t"})
    with pytest.raises(PlatformError) as caught:
        await adapter.post(PostContent(text="Hi"))
    assert not caught.value.retryable


@pytest.mark.parametrize("body", [["a", "list"], {"error": "plain text"}, "<html>"])
def test_an_odd_error_body_is_still_classified(body):
    content = json.dumps(body) if not isinstance(body, str) else body
    response = httpx.Response(500, content=content.encode())
    assert meta_graph.graph_error(response, platform="Facebook", action="post").retryable
    assert MastodonAdapter._classify(response, "post").http_status == 500


# --- #5: Reddit decides by code, never by text ----------------------------------


def _api_error(code: str):
    from asyncpraw.exceptions import RedditAPIException

    return RedditAPIException([[code, "whatever the text says", "sr"]])


class _Response:
    def __init__(self, status):
        self.status = status
        self.headers = {}
        self.text = ""


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (lambda: _api_error("SUBREDDIT_NOEXIST"), {"invalid_content"}),
        (lambda: _api_error("SUBMIT_VALIDATION_FLAIR_REQUIRED"), {"invalid_content"}),
        (lambda: _api_error("NO_SELFS"), {"invalid_content"}),
        (lambda: _api_error("RATELIMIT"), {"rate_limited", "retryable"}),
        (lambda: __import__("asyncprawcore").exceptions.NotFound(_Response(404)), set()),
        (lambda: __import__("asyncprawcore").exceptions.BadRequest(_Response(400)), set()),
        (lambda: __import__("asyncprawcore").exceptions.ServerError(_Response(503)), {"retryable"}),
        (lambda: __import__("asyncprawcore").exceptions.TooManyRequests(_Response(429)), {"rate_limited", "retryable"}),
        (lambda: __import__("asyncpraw").exceptions.MediaPostFailed(), {"invalid_content"}),
        (lambda: __import__("asyncpraw").exceptions.WebSocketException("may still exist", None), set()),
    ],
)
def test_reddit_flags_come_from_codes(exc, expected):
    error = RedditAdapter._classify(exc(), publishes=True)
    flags = {name for name in ("retryable", "rate_limited", "invalid_content") if getattr(error, name)}
    assert flags == expected, error.message


def test_reddit_tells_a_lost_submit_from_no_connection():
    import aiohttp
    from asyncprawcore.exceptions import RequestException

    lost = RequestException(TimeoutError(), (), {})
    assert not RedditAdapter._classify(lost, publishes=True).retryable
    assert RedditAdapter._classify(lost).retryable  # a read is always worth another try

    class _Key:
        ssl = None
        host, port = "oauth.reddit.com", 443

    refused = RequestException(aiohttp.ClientConnectorError(_Key(), OSError("refused")), (), {})
    assert RedditAdapter._classify(refused, publishes=True).retryable


def test_a_reddit_photo_post_says_its_text_is_not_sent(tmp_path):
    photo = tmp_path / "post-1.jpg"
    photo.write_bytes(b"x")
    content = PostContent(text="Words that will not go.", headline="Title", image_paths=[photo])
    shaped = posting_service.shape_for_platform(content, RedditAdapter({}), {"subreddit": "x"})
    assert any("not sent" in w for w in shaped.warnings)


# --- #10: Threads counts bytes ----------------------------------------------------------


async def test_a_quote_that_fits_threads_characters_but_not_its_bytes_is_not_picked(session):
    author = Author(name="Ann")
    session.add(author)
    await session.flush()
    # 488 + 3 + 6 = 497 characters, but 488 + 3 + 12 = 503 bytes once wrapped.
    session.add(Quote(text="q" * 488, author_id=author.id, status="active"))
    await session.commit()

    caps = registry.text_caps({"threads": {}})
    assert caps == {"max_chars": 500, "max_bytes": 500}
    assert await quote_service.select_quote(session, **caps) is None
    picked = await quote_service.select_quote(session, **registry.text_caps({"mastodon": {}}))
    assert picked is not None

    status = await quote_service.pool_status(session, **caps)
    assert status.total_active == 0


def test_the_wrapper_bytes_match_what_is_posted():
    from hub.posting.services.content_builder import format_quote_text

    wrapped = format_quote_text("x", "A")
    assert len(wrapped.encode()) - 2 == quote_service.QUOTE_WRAPPER_BYTES
    assert len(wrapped) - 2 == quote_service.QUOTE_WRAPPER_CHARS


# --- small ------------------------------------------------------------------------------


def test_an_accented_hashtag_keeps_its_letters():
    assert hashtags.clean_tag("#Café") == "Café"
    assert hashtags.clean_tag("words to live by") == "wordstoliveby"


def test_quote_selection_ignores_unknown_platforms():
    assert registry.text_caps({"myspace": {}}) == {"max_chars": None, "max_bytes": None}
