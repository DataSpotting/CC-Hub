"""The Meta adapters: Facebook Pages, and the Graph error handling they share.

Graph endpoints are unreachable from where these were written, so everything
runs against httpx.MockTransport: the real request is built -- paths, form
fields, multipart bodies, signing -- and only the socket is replaced.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image

from hub.posting.services.platforms import facebook, meta_graph
from hub.posting.services.platforms.base import PlatformError, PostContent
from hub.posting.services.platforms.facebook import FacebookAdapter


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "card.png"
    Image.new("RGB", (60, 60), (20, 30, 40)).save(path)
    return path


def graph_client(monkeypatch, module, handler):
    """Point an adapter module at a MockTransport."""
    base = module.API_BASE

    monkeypatch.setattr(
        module,
        "build_client",
        lambda: httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(handler)),
    )


def form(request) -> dict[str, str]:
    """A urlencoded body as a flat dict."""
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def page(**overrides):
    credentials = {"page_id": "1122", "page_access_token": "page-token"}
    credentials.update(overrides)
    return FacebookAdapter(credentials)


# --- shared Graph error handling ---


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (400, 190, set()),  # expired or revoked token
        (403, 200, set()),  # missing permission
        (400, 10, set()),
        (400, 4, {"rate_limited", "retryable"}),
        (400, 17, {"rate_limited", "retryable"}),
        (400, 32, {"rate_limited", "retryable"}),
        (400, 613, {"rate_limited", "retryable"}),
        (400, 100, {"invalid_content"}),  # bad parameter
        (400, 506, {"invalid_content"}),  # duplicate post
        (400, 368, set()),  # policy block
        (500, 1, {"retryable"}),
        (500, 2, {"retryable"}),
        (503, None, {"retryable"}),
    ],
)
def test_graph_errors_map_onto_the_retry_flags(status, code, expected):
    """The retry logic reads these. Wrong, and a revoked token is retried
    three times, or a rate limit never is."""
    body = {"error": {"message": "nope", "code": code}} if code is not None else {}
    error = meta_graph.graph_error(
        httpx.Response(status, json=body), platform="Facebook", action="post"
    )
    for flag in ("rate_limited", "invalid_content", "retryable"):
        assert getattr(error, flag) is (flag in expected), flag


def test_the_container_race_is_retryable_but_a_missing_object_is_not():
    """24/4279009 is Meta lagging behind its own container creation; code 24
    alone is something that really is not there."""
    race = httpx.Response(
        400, json={"error": {"message": "does not exist", "code": 24, "error_subcode": 4279009}}
    )
    missing = httpx.Response(400, json={"error": {"message": "does not exist", "code": 24}})

    race_error = meta_graph.graph_error(race, platform="Threads", action="publish")
    assert race_error.retryable
    assert meta_graph.is_container_not_ready(race_error)

    missing_error = meta_graph.graph_error(missing, platform="Threads", action="publish")
    assert not missing_error.retryable
    assert not meta_graph.is_container_not_ready(missing_error)


def test_the_instagram_post_cap_is_never_retried():
    """A 24h rolling cap will not clear inside the existing retry backoff, so
    unlike a generic rate limit (which shares its bare code, 4) this must not
    be retryable."""
    capped = httpx.Response(
        400,
        json={"error": {"message": "limit reached", "code": 4, "error_subcode": 2207042}},
    )
    error = meta_graph.graph_error(capped, platform="Instagram", action="post")
    assert not error.retryable
    assert not error.rate_limited

    # Code 4 alone, without that subcode, is still the ordinary rate limit.
    ordinary = httpx.Response(400, json={"error": {"message": "slow down", "code": 4}})
    assert meta_graph.graph_error(ordinary, platform="Instagram", action="post").rate_limited


def test_graph_honours_its_own_is_transient_flag():
    response = httpx.Response(
        400, json={"error": {"message": "try later", "code": 9999, "is_transient": True}}
    )
    assert meta_graph.graph_error(response, platform="Facebook", action="post").retryable


def test_a_token_error_says_what_to_do_about_it():
    response = httpx.Response(400, json={"error": {"message": "expired", "code": 190}})
    message = meta_graph.graph_error(response, platform="Facebook", action="post").message
    assert "token" in message and "Settings" in message


def test_a_non_json_error_body_is_still_classified():
    error = meta_graph.graph_error(
        httpx.Response(502, text="<html>bad gateway</html>"), platform="Facebook", action="post"
    )
    assert error.retryable


def test_appsecret_proof_is_the_hmac_meta_expects():
    expected = hmac.new(b"shh", b"tok", hashlib.sha256).hexdigest()
    assert meta_graph.appsecret_proof("shh", "tok") == expected


# --- Facebook ---


async def test_a_text_post_goes_to_the_page_feed(monkeypatch):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["form"] = form(request)
        return httpx.Response(200, json={"id": "1122_3344"})

    graph_client(monkeypatch, facebook, handler)
    result = await page().post(PostContent(text="Hello, Page."))

    assert seen["path"] == f"/{meta_graph.GRAPH_VERSION}/1122/feed"
    assert seen["form"]["message"] == "Hello, Page."
    assert seen["form"]["access_token"] == "page-token"
    assert "appsecret_proof" not in seen["form"]
    assert result.external_id == "1122_3344"
    assert result.url == "https://www.facebook.com/1122_3344"


async def test_a_link_uses_the_link_field_on_a_text_post(monkeypatch):
    seen = {}

    def handler(request):
        seen.update(form(request))
        return httpx.Response(200, json={"id": "1_2"})

    graph_client(monkeypatch, facebook, handler)
    await page().post(PostContent(text="Read this.", link="https://example.com/a"))

    assert seen["link"] == "https://example.com/a"
    assert seen["message"] == "Read this."


async def test_one_image_is_uploaded_as_bytes_not_fetched_from_a_url(monkeypatch, image):
    """Why Facebook works from a machine Meta cannot reach."""
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["type"] = request.headers.get("content-type", "")
        seen["body"] = request.content
        return httpx.Response(200, json={"id": "photo1", "post_id": "1122_99"})

    graph_client(monkeypatch, facebook, handler)
    result = await page().post(PostContent(text="A card.", image_paths=[image]))

    assert seen["path"].endswith("/1122/photos")
    assert seen["type"].startswith("multipart/form-data")
    assert b'name="source"' in seen["body"]
    assert b"\x89PNG" in seen["body"], "the image bytes were not sent"
    assert b"A card." in seen["body"]
    assert result.external_id == "1122_99"


async def test_a_link_on_an_image_post_is_kept_in_the_caption(monkeypatch, image):
    """A photo post has no link field; dropping it silently would lose it."""
    seen = {}

    def handler(request):
        seen["body"] = request.content
        return httpx.Response(200, json={"id": "p", "post_id": "1_2"})

    graph_client(monkeypatch, facebook, handler)
    await page().post(
        PostContent(text="A card.", image_paths=[image], link="https://example.com/x")
    )
    assert b"https://example.com/x" in seen["body"]


async def test_several_images_become_one_post_not_several(monkeypatch, image, tmp_path):
    second = tmp_path / "two.png"
    Image.new("RGB", (60, 60)).save(second)
    calls = []

    def handler(request):
        if request.url.path.endswith("/photos"):
            calls.append(("photo", b'name="published"\r\n\r\nfalse' in request.content))
            return httpx.Response(200, json={"id": f"media{len(calls)}"})
        calls.append(("feed", form(request)))
        return httpx.Response(200, json={"id": "1122_77"})

    graph_client(monkeypatch, facebook, handler)
    result = await page().post(PostContent(text="Two.", image_paths=[image, second]))

    photos = [c for c in calls if c[0] == "photo"]
    assert len(photos) == 2
    assert all(unpublished for _, unpublished in photos), "an image went out on its own"

    feed = [c[1] for c in calls if c[0] == "feed"]
    assert len(feed) == 1
    assert json.loads(feed[0]["attached_media[0]"]) == {"media_fbid": "media1"}
    assert json.loads(feed[0]["attached_media[1]"]) == {"media_fbid": "media2"}
    assert result.external_id == "1122_77"


async def test_the_app_secret_signs_every_call_when_given(monkeypatch):
    seen = {}

    def handler(request):
        seen.update(form(request))
        return httpx.Response(200, json={"id": "1_2"})

    graph_client(monkeypatch, facebook, handler)
    await page(app_secret="shh").post(PostContent(text="Signed."))

    assert seen["appsecret_proof"] == meta_graph.appsecret_proof("shh", "page-token")


async def test_a_graph_error_on_post_raises_with_the_right_flags(monkeypatch):
    graph_client(
        monkeypatch,
        facebook,
        lambda request: httpx.Response(400, json={"error": {"message": "limit", "code": 32}}),
    )
    with pytest.raises(PlatformError) as caught:
        await page().post(PostContent(text="Hello."))
    assert caught.value.rate_limited and caught.value.retryable


async def test_a_network_failure_is_retryable(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no route")

    graph_client(monkeypatch, facebook, handler)
    with pytest.raises(PlatformError) as caught:
        await page().post(PostContent(text="Hello."))
    assert caught.value.retryable


def test_too_many_images_is_refused_before_any_call(image):
    with pytest.raises(PlatformError) as caught:
        page().validate(PostContent(text="x", image_paths=[image] * 11))
    assert caught.value.invalid_content


async def test_verify_reports_the_page(monkeypatch):
    seen = {}

    def handler(request):
        # verify() also asks /me/permissions; only the Page lookup is checked here.
        if request.url.path.endswith("/1122"):
            seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"id": "1122", "name": "Quote Hub", "followers_count": 12})

    graph_client(monkeypatch, facebook, handler)
    result = await page().verify()

    assert result.ok and result.account == "Quote Hub"
    assert "12 followers" in result.detail
    assert "name" in seen["params"]["fields"]


async def test_verify_explains_an_expired_token(monkeypatch):
    graph_client(
        monkeypatch,
        facebook,
        lambda request: httpx.Response(
            400, json={"error": {"message": "Session has expired", "code": 190}}
        ),
    )
    result = await page().verify()
    assert not result.ok
    assert "token" in result.detail


async def test_verify_without_credentials_does_not_raise():
    assert not (await FacebookAdapter({}).verify()).ok


# --- the token helper ---


async def test_page_tokens_exchanges_then_lists_pages(monkeypatch):
    """The dance scripts/meta_token.py does: short user token -> long-lived
    user token -> each Page's token, checked for an expiry."""
    calls = []

    def handler(request):
        path, params = request.url.path, dict(request.url.params)
        calls.append(path)
        if path.endswith("/oauth/access_token"):
            assert params["grant_type"] == "fb_exchange_token"
            assert params["fb_exchange_token"] == "short"
            return httpx.Response(200, json={"access_token": "long-user"})
        if path.endswith("/me/accounts"):
            assert params["access_token"] == "long-user", "used the short token"
            return httpx.Response(
                200, json={"data": [{"id": "1122", "name": "Quote Hub", "access_token": "pg"}]}
            )
        if path.endswith("/debug_token"):
            assert params["access_token"] == "app|secret"
            return httpx.Response(200, json={"data": {"expires_at": 0}})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        base_url=facebook.API_BASE, transport=httpx.MockTransport(handler)
    ) as client:
        pages = await facebook.page_tokens(
            client, app_id="app", app_secret="secret", user_token="short"
        )

    assert pages == [
        {"id": "1122", "name": "Quote Hub", "access_token": "pg", "expires": "never"}
    ]
    assert calls[0].endswith("/oauth/access_token")


async def test_page_tokens_reports_a_bad_exchange():
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "bad token", "code": 190}})

    async with httpx.AsyncClient(
        base_url=facebook.API_BASE, transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(PlatformError):
            await facebook.page_tokens(client, app_id="a", app_secret="b", user_token="c")


# --- Threads ---

from datetime import timedelta  # noqa: E402

from sqlalchemy import select  # noqa: E402

from hub.posting.config import settings  # noqa: E402
from hub.posting.models import ApiCredential  # noqa: E402
from hub.posting.security import decrypt_secret, encrypt_secret  # noqa: E402
from hub.posting.services import token_refresh  # noqa: E402
from hub.posting.services.platforms import threads  # noqa: E402
from hub.posting.services.platforms.threads import ThreadsAdapter  # noqa: E402
from hub.posting.timeutils import utcnow  # noqa: E402


@pytest.fixture(autouse=True)
def no_threads_waiting(monkeypatch):
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(threads, "PUBLISH_RETRY_SECONDS", 0)


def container_check(request) -> bool:
    """The status poll every post now makes before publishing."""
    return request.method == "GET" and "status" in request.url.params.get("fields", "")


def threads_client(monkeypatch, handler):
    monkeypatch.setattr(
        threads,
        "build_client",
        lambda: httpx.AsyncClient(base_url=threads.HOST, transport=httpx.MockTransport(handler)),
    )


def account(**overrides):
    credentials = {"access_token": "th-token"}
    credentials.update(overrides)
    return ThreadsAdapter(credentials)


@pytest.fixture
def public(monkeypatch, tmp_path):
    """A droplet: public HTTPS, with generated cards under a known directory."""
    monkeypatch.setattr(settings, "public_base_url", "https://posts.example.com")
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    card = settings.generated_dir / "quote-1-square-abc.jpg"
    Image.new("RGB", (1080, 1080)).save(card)
    return card


def test_threads_counts_emoji_as_their_utf8_bytes():
    """A rocket is four of the 500, not one -- counting characters would let an
    emoji-heavy post through validation and have Threads reject it."""
    assert account().text_length("hi") == 2
    assert account().text_length("\U0001F680") == 4


def test_threads_refuses_emoji_padding_past_its_limit():
    with pytest.raises(PlatformError) as caught:
        account().validate(PostContent(text="\U0001F680" * 130))  # 130 chars, 520 bytes
    assert caught.value.invalid_content


async def test_a_text_post_is_created_then_published(monkeypatch):
    calls = []

    def handler(request):
        params = dict(request.url.params)
        calls.append((request.method, request.url.path, params))
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "container-1"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        if request.url.path.endswith("/threads_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(200, json={"permalink": "https://www.threads.net/@me/post/x"})

    threads_client(monkeypatch, handler)
    result = await account().post(PostContent(text="A thought."))

    create, check, publish = calls[0], calls[1], calls[2]
    assert check[1] == "/v1.0/container-1", "a text post was published unchecked"
    assert create[1] == "/v1.0/me/threads"
    assert create[2]["media_type"] == "TEXT"
    assert create[2]["text"] == "A thought."
    assert publish[1] == "/v1.0/me/threads_publish"
    assert publish[2]["creation_id"] == "container-1"
    assert result.external_id == "post-9"
    assert result.url == "https://www.threads.net/@me/post/x"


async def test_a_topic_tag_is_sent_when_given(monkeypatch):
    seen = {}

    def handler(request):
        if request.url.path.endswith("/threads"):
            seen.update(dict(request.url.params))
            return httpx.Response(200, json={"id": "container-1"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        if request.url.path.endswith("/threads_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(200, json={})

    threads_client(monkeypatch, handler)
    await account().post(PostContent(text="A thought."), {"topic_tag": "Motivation"})

    assert seen["topic_tag"] == "Motivation"


async def test_no_topic_tag_param_is_sent_when_none_is_given(monkeypatch):
    seen = {}

    def handler(request):
        if request.url.path.endswith("/threads"):
            seen.update(dict(request.url.params))
            return httpx.Response(200, json={"id": "container-1"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        if request.url.path.endswith("/threads_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(200, json={})

    threads_client(monkeypatch, handler)
    await account().post(PostContent(text="A thought."))

    assert "topic_tag" not in seen


async def test_an_explicit_user_id_is_used(monkeypatch):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        return httpx.Response(200, json={"id": "x"})

    threads_client(monkeypatch, handler)
    await account(user_id="1789").post(PostContent(text="Hi."))
    assert paths[0] == "/v1.0/1789/threads"


async def test_a_missing_permalink_does_not_fail_a_published_post(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "c"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        if request.url.path.endswith("/threads_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(500, json={"error": {"code": 2, "message": "later"}})

    threads_client(monkeypatch, handler)
    result = await account().post(PostContent(text="Hi."))
    assert result.external_id == "post-9"
    assert result.url is None


def test_an_image_is_refused_when_meta_cannot_reach_it(monkeypatch, tmp_path):
    """Locally, Threads image posts are refused with a reason rather than sent
    to fail inside Meta."""
    monkeypatch.setattr(settings, "public_base_url", "http://127.0.0.1:8080")
    card = tmp_path / "card.png"
    Image.new("RGB", (60, 60)).save(card)

    with pytest.raises(PlatformError) as caught:
        account().validate(PostContent(text="x", image_paths=[card]))
    assert caught.value.invalid_content
    assert "PUBLIC_BASE_URL" in caught.value.message


def test_an_image_that_is_not_a_generated_card_is_refused(public, tmp_path):
    """Uploads are deliberately not served publicly, so Meta could not fetch one."""
    upload = tmp_path / "private.png"
    Image.new("RGB", (60, 60)).save(upload)
    with pytest.raises(PlatformError) as caught:
        account().validate(PostContent(text="x", image_paths=[upload]))
    assert "generated quote card" in caught.value.message


def test_a_generated_card_maps_to_its_public_url(public):
    assert threads.public_url_for(public) == (
        "https://posts.example.com/media/generated/quote-1-square-abc.jpg"
    )


async def test_an_image_post_waits_for_the_container(monkeypatch, public):
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)
    checks = {"n": 0}
    sent = {}

    def handler(request):
        path, params = request.url.path, dict(request.url.params)
        if path.endswith("/threads"):
            sent.update(params)
            return httpx.Response(200, json={"id": "c1"})
        if path == "/v1.0/c1":
            checks["n"] += 1
            status = "FINISHED" if checks["n"] >= 3 else "IN_PROGRESS"
            return httpx.Response(200, json={"status": status})
        if path.endswith("/threads_publish"):
            assert checks["n"] >= 3, "published before the image was processed"
            return httpx.Response(200, json={"id": "p1"})
        return httpx.Response(200, json={})

    threads_client(monkeypatch, handler)
    await account().post(PostContent(text="Card.", image_paths=[public]))

    assert sent["media_type"] == "IMAGE"
    assert sent["image_url"].startswith("https://posts.example.com/media/generated/")
    assert checks["n"] == 3


async def test_a_container_that_errors_is_not_retried(monkeypatch, public):
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)

    def handler(request):
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"status": "ERROR", "error_message": "fetch failed"})

    threads_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await account().post(PostContent(text="Card.", image_paths=[public]))
    assert caught.value.invalid_content and not caught.value.retryable


async def test_a_container_stuck_processing_is_retryable(monkeypatch, public):
    monkeypatch.setattr(threads, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(threads, "CONTAINER_POLL_ATTEMPTS", 2)

    def handler(request):
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"status": "IN_PROGRESS"})

    threads_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await account().post(PostContent(text="Card.", image_paths=[public]))
    assert caught.value.retryable


NOT_READY = {
    "error": {
        "message": "The requested resource does not exist",
        "code": 24,
        "error_subcode": 4279009,
    }
}


async def test_a_publish_that_beats_its_container_is_retried_once_it_exists(monkeypatch):
    """Meta's publish endpoint can lag behind container creation and call a
    container made moments earlier missing. Retrying the same container works;
    creating a new one would risk two posts."""
    created, published = [], []

    def handler(request):
        if request.url.path.endswith("/threads"):
            created.append(1)
            return httpx.Response(200, json={"id": "c1"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        if request.url.path.endswith("/threads_publish"):
            published.append(request.url.params["creation_id"])
            if len(published) == 1:
                return httpx.Response(400, json=NOT_READY)
            return httpx.Response(200, json={"id": "post-1"})
        return httpx.Response(200, json={})

    threads_client(monkeypatch, handler)
    result = await account().post(PostContent(text="Hello."))

    assert result.external_id == "post-1"
    assert published == ["c1", "c1"], "retried with a different container"
    assert len(created) == 1, "made a second container"


async def test_a_container_that_never_appears_is_left_to_the_scheduler(monkeypatch):
    """Out of in-adapter attempts, it must be retryable -- so the scheduler's
    own backoff tries again instead of the post sitting failed."""
    published = []

    def handler(request):
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "c1"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        published.append(1)
        return httpx.Response(400, json=NOT_READY)

    threads_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await account().post(PostContent(text="Hello."))

    assert caught.value.retryable
    assert len(published) == threads.PUBLISH_ATTEMPTS


async def test_other_publish_errors_are_not_retried_in_the_adapter(monkeypatch):
    """Code 24 without that subcode can mean an object that really is gone."""
    published = []

    def handler(request):
        if request.url.path.endswith("/threads"):
            return httpx.Response(200, json={"id": "c1"})
        if container_check(request):
            return httpx.Response(200, json={"status": "FINISHED"})
        published.append(1)
        return httpx.Response(400, json={"error": {"message": "gone", "code": 24}})

    threads_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await account().post(PostContent(text="Hello."))

    assert len(published) == 1
    assert not caught.value.retryable


async def test_threads_verify_reports_the_handle_and_the_image_caveat(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "http://127.0.0.1:8080")
    threads_client(
        monkeypatch,
        lambda request: httpx.Response(200, json={"id": "1", "username": "quotehub"}),
    )
    result = await account().verify()
    assert result.ok and result.account == "quotehub"
    assert "image posts need PUBLIC_BASE_URL" in result.detail


async def test_threads_refresh_returns_the_new_token(monkeypatch):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"access_token": "new", "expires_in": 5184000})

    threads_client(monkeypatch, handler)
    renewed = await account().refresh_credentials()

    assert seen["path"] == "/refresh_access_token"
    assert seen["params"]["grant_type"] == "th_refresh_token"
    assert seen["params"]["access_token"] == "th-token"
    assert renewed == {"access_token": "new", "expires_in": 5184000}


async def test_exchange_for_long_lived(monkeypatch):
    def handler(request):
        params = dict(request.url.params)
        assert request.url.path == "/access_token"
        assert params["grant_type"] == "th_exchange_token"
        return httpx.Response(200, json={"access_token": "long", "expires_in": 5184000})

    async with httpx.AsyncClient(
        base_url=threads.HOST, transport=httpx.MockTransport(handler)
    ) as client:
        result = await threads.exchange_for_long_lived(
            client, app_secret="s", short_token="short"
        )
    assert result["access_token"] == "long"


# --- token refresh ---


async def save_threads(session, token="old-token", **config):
    row = ApiCredential(
        platform="threads",
        access_token=encrypt_secret(token),
        other_config=dict(config),
        is_active=True,
    )
    session.add(row)
    await session.commit()
    return row.id


async def stored(session):
    await session.rollback()
    return (
        await session.execute(select(ApiCredential).where(ApiCredential.platform == "threads"))
    ).scalar_one()


def test_only_platforms_with_expiring_tokens_are_refreshable():
    assert token_refresh.refreshable("threads")
    assert not token_refresh.refreshable("facebook")
    assert not token_refresh.refreshable("bluesky")


async def test_a_first_sighting_starts_the_clock_without_calling_meta(session, monkeypatch):
    """Meta refuses to refresh a token under a day old, and a token pasted this
    afternoon may be exactly that."""
    await save_threads(session)

    def handler(request):
        raise AssertionError("refreshed a token of unknown age")

    threads_client(monkeypatch, handler)
    outcomes = await token_refresh.refresh_due_tokens()

    assert outcomes == {"threads": "baseline"}
    row = await stored(session)
    assert row.other_config[token_refresh.REFRESHED_AT]


async def test_a_token_renewed_this_week_is_left_alone(session, monkeypatch):
    await save_threads(session, **{token_refresh.REFRESHED_AT: utcnow().isoformat()})
    threads_client(monkeypatch, lambda request: pytest.fail("refreshed a fresh token"))

    assert await token_refresh.refresh_due_tokens() == {"threads": "fresh"}


async def test_a_due_token_is_renewed_and_stored_encrypted(session, monkeypatch):
    week_ago = (utcnow() - timedelta(days=8)).isoformat()
    await save_threads(session, **{token_refresh.REFRESHED_AT: week_ago})
    threads_client(
        monkeypatch,
        lambda request: httpx.Response(200, json={"access_token": "new-token", "expires_in": 5184000}),
    )

    now = utcnow()
    assert await token_refresh.refresh_due_tokens(now=now) == {"threads": "refreshed"}

    row = await stored(session)
    assert row.access_token != "new-token", "stored in the clear"
    assert decrypt_secret(row.access_token) == "new-token"
    assert row.other_config[token_refresh.REFRESHED_AT] == now.isoformat()
    assert row.other_config[token_refresh.EXPIRES_AT] == (now + timedelta(days=60)).isoformat()


async def test_a_failed_renewal_keeps_the_old_token_and_says_so(session, monkeypatch):
    """A failed renewal of a token with weeks left must not become an outage."""
    week_ago = (utcnow() - timedelta(days=8)).isoformat()
    await save_threads(session, **{token_refresh.REFRESHED_AT: week_ago})
    threads_client(
        monkeypatch,
        lambda request: httpx.Response(400, json={"error": {"code": 190, "message": "expired"}}),
    )

    assert await token_refresh.refresh_due_tokens() == {"threads": "failed"}

    row = await stored(session)
    assert decrypt_secret(row.access_token) == "old-token"
    assert "expired" in row.other_config[token_refresh.REFRESH_ERROR]
    assert token_refresh.token_status("threads", row.other_config)["warn"]


async def test_a_later_success_clears_the_recorded_failure(session, monkeypatch):
    week_ago = (utcnow() - timedelta(days=8)).isoformat()
    await save_threads(
        session,
        **{token_refresh.REFRESHED_AT: week_ago, token_refresh.REFRESH_ERROR: "old failure"},
    )
    threads_client(
        monkeypatch,
        lambda request: httpx.Response(200, json={"access_token": "t", "expires_in": 5184000}),
    )
    await token_refresh.refresh_due_tokens()

    row = await stored(session)
    assert token_refresh.REFRESH_ERROR not in row.other_config


def test_a_token_close_to_expiry_warns():
    soon = (utcnow() + timedelta(days=5)).isoformat()
    later = (utcnow() + timedelta(days=50)).isoformat()
    assert token_refresh.token_status("threads", {token_refresh.EXPIRES_AT: soon})["warn"]
    assert not token_refresh.token_status("threads", {token_refresh.EXPIRES_AT: later})["warn"]


def test_platforms_whose_tokens_do_not_expire_have_no_status():
    assert token_refresh.token_status("facebook", {}) is None


# --- Instagram ---

from hub.posting.services.platforms import instagram  # noqa: E402
from hub.posting.services.platforms.instagram import InstagramAdapter  # noqa: E402


@pytest.fixture(autouse=True)
def no_instagram_waiting(monkeypatch):
    monkeypatch.setattr(instagram, "CONTAINER_POLL_SECONDS", 0)
    monkeypatch.setattr(instagram, "PUBLISH_RETRY_SECONDS", 0)


def instagram_client(monkeypatch, handler):
    monkeypatch.setattr(
        instagram,
        "build_client",
        lambda: httpx.AsyncClient(
            base_url=instagram.API_BASE, transport=httpx.MockTransport(handler)
        ),
    )


def ig_account(**overrides):
    credentials = {"ig_user_id": "17841400", "access_token": "ig-token"}
    credentials.update(overrides)
    return InstagramAdapter(credentials)


def ig_container_check(request) -> bool:
    """The status poll every image post makes before publishing."""
    return request.method == "GET" and "status_code" in request.url.params.get("fields", "")


def test_instagram_has_no_text_only_post():
    with pytest.raises(PlatformError) as caught:
        ig_account().validate(PostContent(text="Just words."))
    assert caught.value.invalid_content
    assert "text-only" in caught.value.message


def test_instagram_refuses_more_than_one_image(public, tmp_path):
    second = tmp_path / "second.jpg"
    Image.new("RGB", (60, 60)).save(second)
    with pytest.raises(PlatformError) as caught:
        ig_account().validate(PostContent(text="x", image_paths=[public, second]))
    assert caught.value.invalid_content


def test_instagram_refuses_a_non_jpeg_image(public):
    non_jpeg = public.parent / "quote-2-square-def.png"
    Image.new("RGB", (1080, 1080)).save(non_jpeg)
    with pytest.raises(PlatformError) as caught:
        ig_account().validate(PostContent(text="x", image_paths=[non_jpeg]))
    assert caught.value.invalid_content
    assert "JPEG" in caught.value.message


def test_instagram_refuses_an_image_when_meta_cannot_reach_it(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "public_base_url", "http://127.0.0.1:8080")
    card = tmp_path / "card.jpg"
    Image.new("RGB", (60, 60)).save(card)
    with pytest.raises(PlatformError) as caught:
        ig_account().validate(PostContent(text="x", image_paths=[card]))
    assert caught.value.invalid_content
    assert "PUBLIC_BASE_URL" in caught.value.message


def test_instagram_refuses_an_image_that_is_not_a_generated_card(public, tmp_path):
    upload = tmp_path / "private.jpg"
    Image.new("RGB", (60, 60)).save(upload)
    with pytest.raises(PlatformError) as caught:
        ig_account().validate(PostContent(text="x", image_paths=[upload]))
    assert "generated quote card" in caught.value.message


async def test_an_instagram_post_is_created_polled_then_published(monkeypatch, public):
    calls = []

    def handler(request):
        path, params = request.url.path, dict(request.url.params)
        calls.append((request.method, path, params))
        if path.endswith("/media") and request.method == "POST":
            return httpx.Response(200, json={"id": "container-1"})
        if ig_container_check(request):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(200, json={"permalink": "https://www.instagram.com/p/xyz/"})

    instagram_client(monkeypatch, handler)
    result = await ig_account().post(PostContent(text="A quote.", image_paths=[public]))

    create, check, publish = calls[0], calls[1], calls[2]
    assert check[1] == f"/{meta_graph.GRAPH_VERSION}/container-1", (
        "an image post was published unchecked"
    )
    assert create[1] == f"/{meta_graph.GRAPH_VERSION}/17841400/media"
    assert create[2]["image_url"].startswith("https://posts.example.com/media/generated/")
    assert create[2]["caption"] == "A quote."
    assert publish[1] == f"/{meta_graph.GRAPH_VERSION}/17841400/media_publish"
    assert publish[2]["creation_id"] == "container-1"
    assert result.external_id == "post-9"
    assert result.url == "https://www.instagram.com/p/xyz/"


async def test_an_instagram_post_sends_the_description_option_as_alt_text(
    monkeypatch, public
):
    calls = []

    def handler(request):
        path = request.url.path
        calls.append((request.method, path, dict(request.url.params)))
        if path.endswith("/media") and request.method == "POST":
            return httpx.Response(200, json={"id": "container-1"})
        if ig_container_check(request):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(200, json={"permalink": None})

    instagram_client(monkeypatch, handler)
    await ig_account().post(
        PostContent(text="A quote.", image_paths=[public], image_alt="Fallback text"),
        options={"description": "  A person reading by a window  "},
    )

    create = calls[0]
    assert create[2]["alt_text"] == "A person reading by a window"


async def test_an_instagram_post_falls_back_to_image_alt_with_no_description(
    monkeypatch, public
):
    calls = []

    def handler(request):
        path = request.url.path
        calls.append((request.method, path, dict(request.url.params)))
        if path.endswith("/media") and request.method == "POST":
            return httpx.Response(200, json={"id": "container-1"})
        if ig_container_check(request):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "post-9"})
        return httpx.Response(200, json={"permalink": None})

    instagram_client(monkeypatch, handler)
    await ig_account().post(
        PostContent(text="A quote.", image_paths=[public], image_alt="Fallback text")
    )

    create = calls[0]
    assert create[2]["alt_text"] == "Fallback text"


async def test_an_instagram_container_that_errors_is_not_retried(monkeypatch, public):
    def handler(request):
        if request.url.path.endswith("/media") and request.method == "POST":
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"status_code": "ERROR"})

    instagram_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await ig_account().post(PostContent(text="x", image_paths=[public]))
    assert caught.value.invalid_content and not caught.value.retryable


async def test_an_instagram_container_stuck_processing_is_retryable(monkeypatch, public):
    monkeypatch.setattr(instagram, "CONTAINER_POLL_ATTEMPTS", 2)

    def handler(request):
        if request.url.path.endswith("/media") and request.method == "POST":
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"status_code": "IN_PROGRESS"})

    instagram_client(monkeypatch, handler)
    with pytest.raises(PlatformError) as caught:
        await ig_account().post(PostContent(text="x", image_paths=[public]))
    assert caught.value.retryable


async def test_an_instagram_publish_that_beats_its_container_is_retried(monkeypatch, public):
    """Same race Threads has: the publish endpoint can lag behind container
    creation. Retrying the same container works; a new one risks two posts."""
    created, published = [], []

    def handler(request):
        if request.url.path.endswith("/media") and request.method == "POST":
            created.append(1)
            return httpx.Response(200, json={"id": "c1"})
        if ig_container_check(request):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.url.path.endswith("/media_publish"):
            published.append(request.url.params["creation_id"])
            if len(published) == 1:
                return httpx.Response(400, json=NOT_READY)
            return httpx.Response(200, json={"id": "post-1"})
        return httpx.Response(200, json={})

    instagram_client(monkeypatch, handler)
    result = await ig_account().post(PostContent(text="x", image_paths=[public]))

    assert result.external_id == "post-1"
    assert published == ["c1", "c1"], "retried with a different container"
    assert len(created) == 1, "made a second container"


async def test_instagram_verify_reports_the_handle(monkeypatch):
    instagram_client(
        monkeypatch,
        lambda request: httpx.Response(200, json={"id": "17841400", "username": "quotehub"}),
    )
    result = await ig_account().verify()
    assert result.ok and result.account == "quotehub"


async def test_instagram_verify_without_credentials_does_not_raise():
    assert not (await InstagramAdapter({}).verify()).ok


def test_instagram_login_token_uses_the_instagram_host():
    """An IGAA token is rejected with code 190 by graph.facebook.com."""
    adapter = InstagramAdapter({"ig_user_id": "1", "access_token": "IGAAxyz", "app_secret": "s"})
    assert str(adapter._client().base_url).startswith("https://graph.instagram.com/")
    assert "appsecret_proof" not in adapter._auth()

    page = InstagramAdapter({"ig_user_id": "1", "access_token": "EAAxyz", "app_secret": "s"})
    assert str(page._client().base_url).startswith("https://graph.facebook.com/")
    assert "appsecret_proof" in page._auth()


# --- Live token checks -----------------------------------------------------------


def _debug_answer(**data):
    return httpx.Response(200, json={"data": {"is_valid": True, **data}})


async def test_facebook_asks_meta_when_its_page_token_ends(monkeypatch):
    from datetime import datetime

    from hub.posting.services.platforms import facebook

    answers = iter([
        _debug_answer(expires_at=1796353806, data_access_expires_at=1798949668),
        _debug_answer(expires_at=0),
        httpx.Response(200, json={"data": {"is_valid": False, "error": {"message": "Session has expired"}}}),
        httpx.Response(400, json={"error": {"code": 190, "message": "Malformed access token"}}),
    ])

    def handler(request):
        assert request.url.path.endswith("/debug_token")
        assert request.url.params["input_token"] == "page-token"
        return next(answers)

    graph_client(monkeypatch, facebook, handler)
    adapter = facebook.FacebookAdapter({"page_id": "1", "page_access_token": "page-token"})
    check = await adapter.check_token()
    assert check.valid and check.expires_at == datetime(2026, 12, 4, 3, 10, 6)
    assert check.data_access_expires_at is not None
    assert (await adapter.check_token()).expires_at is None, "0 is Meta's never"
    dead = await adapter.check_token()
    assert not dead.valid and "expired" in dead.reason
    assert not (await adapter.check_token()).valid


async def test_the_daily_check_stores_meta_s_answer_and_warns_in_time(session, monkeypatch):
    from hub.posting.services.platforms import facebook
    from hub.posting.services.platforms.base import TokenCheck

    session.add(ApiCredential(platform="facebook", other_config={"page_id": "1"}, is_active=True))
    await session.commit()

    async def creds(_session, platform):
        return {"page_id": "1", "page_access_token": "t"}

    monkeypatch.setattr(token_refresh.registry, "load_credentials", creds)
    now = utcnow()
    answer = {"check": TokenCheck(valid=True, expires_at=now + timedelta(days=60))}

    async def check(self):
        if isinstance(answer["check"], Exception):
            raise answer["check"]
        return answer["check"]

    monkeypatch.setattr(facebook.FacebookAdapter, "check_token", check)

    async def reload():
        # check_tokens commits from its own session; drop this one's snapshot.
        await session.rollback()
        return (await session.execute(
            select(ApiCredential).where(ApiCredential.platform == "facebook"))).scalar_one()

    def status():
        return token_refresh.token_status("facebook", row.other_config, now=now)

    assert await token_refresh.check_tokens(now=now) == {"facebook": "ok"}
    row = await reload()
    assert status()["days_left"] == 60 and not status()["warn"] and not status()["renews"]

    answer["check"] = TokenCheck(valid=True, expires_at=now + timedelta(days=10))
    await token_refresh.check_tokens(now=now)
    row = await reload()
    assert status()["warn"], "ten days left"

    answer["check"] = PlatformError("Meta could not be reached")
    assert await token_refresh.check_tokens(now=now) == {"facebook": "failed"}
    row = await reload()
    assert status()["days_left"] == 10 and status()["check_failed"], "the last good answer stands"

    answer["check"] = TokenCheck(valid=True, expires_at=None)
    await token_refresh.check_tokens(now=now)
    row = await reload()
    assert status()["never_expires"] and not status()["warn"]

    answer["check"] = TokenCheck(valid=False, reason="Session has expired")
    assert await token_refresh.check_tokens(now=now) == {"facebook": "invalid"}
    row = await reload()
    assert status()["warn"] and "expired" in status()["invalid"]


async def test_an_instagram_login_token_is_renewed_and_a_facebook_one_is_checked(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.url.path))
        if request.url.path == "/refresh_access_token":
            assert request.url.params["grant_type"] == "ig_refresh_token"
            return httpx.Response(200, json={"access_token": "IGnew", "expires_in": 5184000})
        if request.url.path.endswith("/debug_token"):
            return _debug_answer(expires_at=0)
        return httpx.Response(404)

    monkeypatch.setattr(instagram, "build_client", lambda *a, **k: httpx.AsyncClient(
        base_url=a[0] if a else instagram.API_BASE, transport=httpx.MockTransport(handler)))

    ig_login = InstagramAdapter({"ig_user_id": "1", "access_token": "IGAAold"})
    assert ig_login.renews_token() and await ig_login.check_token() is None
    assert await ig_login.refresh_credentials() == {"access_token": "IGnew", "expires_in": 5184000}
    assert ("graph.instagram.com", "/refresh_access_token") in seen

    via_facebook = InstagramAdapter({"ig_user_id": "1", "access_token": "EAAxyz"})
    assert not via_facebook.renews_token() and await via_facebook.refresh_credentials() is None
    assert (await via_facebook.check_token()).expires_at is None
    assert token_refresh.checkable("instagram") and token_refresh.checkable("facebook")
    assert not token_refresh.checkable("threads")


async def test_settings_offers_a_check_now(monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from hub.posting import main, security

    async def noop():
        return None

    async def checked(**_):
        return {"facebook": "ok", "instagram": "failed"}

    monkeypatch.setattr(main.scheduler_service, "start", noop)
    monkeypatch.setattr(main.scheduler_service, "stop", noop)
    monkeypatch.setattr(main, "dispose_engine", noop)
    monkeypatch.setattr(token_refresh, "check_tokens", checked)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("pw"))
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t", follow_redirects=True) as c:
        await c.post("/login", data={"password": "pw", "next": "/"})
        assert "Check tokens now" in (await c.get("/settings")).text
        page = (await c.post("/settings/tokens/check")).text
    assert "Tokens checked: facebook fine, instagram could not reach Meta" in page


async def test_one_platform_raising_does_not_stop_the_others_renewing(session, monkeypatch):
    """Only PlatformError was caught per platform: anything else from one
    adapter -- here Instagram, which comes first -- ended the whole pass, so
    Threads went unrenewed and the token check never ran."""
    from hub.posting.services.platforms import instagram

    week_ago = (utcnow() - timedelta(days=8)).isoformat()
    session.add(ApiCredential(
        platform="instagram", other_config={token_refresh.REFRESHED_AT: week_ago}, is_active=True,
    ))
    await save_threads(session, **{token_refresh.REFRESHED_AT: week_ago})

    async def broken(self):
        raise RuntimeError("an adapter bug")

    monkeypatch.setattr(instagram.InstagramAdapter, "renews_token", lambda self: True)
    monkeypatch.setattr(instagram.InstagramAdapter, "refresh_credentials", broken)
    threads_client(
        monkeypatch,
        lambda request: httpx.Response(200, json={"access_token": "new-token", "expires_in": 5184000}),
    )

    outcomes = await token_refresh.refresh_due_tokens()
    assert outcomes == {"instagram": "failed", "threads": "refreshed"}
    await session.rollback()
    ig = (await session.execute(
        select(ApiCredential).where(ApiCredential.platform == "instagram"))).scalar_one()
    assert "RuntimeError" in ig.other_config[token_refresh.REFRESH_ERROR], "the page must say so"


async def test_one_platform_raising_does_not_stop_the_token_checks(session, monkeypatch):
    from hub.posting.services.platforms import facebook, instagram
    from hub.posting.services.platforms.base import TokenCheck

    session.add(ApiCredential(platform="facebook", other_config={"page_id": "1"}, is_active=True))
    session.add(ApiCredential(platform="instagram", other_config={}, is_active=True))
    await session.commit()

    async def creds(_session, platform):
        return {"page_id": "1", "page_access_token": "t", "access_token": "t", "ig_user_id": "1"}

    async def broken(self):
        raise KeyError("expires_at")

    async def fine(self):
        return TokenCheck(valid=True, expires_at=None)

    monkeypatch.setattr(token_refresh.registry, "load_credentials", creds)
    monkeypatch.setattr(facebook.FacebookAdapter, "check_token", broken)
    monkeypatch.setattr(instagram.InstagramAdapter, "check_token", fine)
    monkeypatch.setattr(instagram.InstagramAdapter, "has_credentials", lambda self: True)

    assert await token_refresh.check_tokens() == {"facebook": "failed", "instagram": "ok"}
