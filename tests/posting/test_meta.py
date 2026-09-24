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

from services.platforms import facebook, meta_graph
from services.platforms.base import PlatformError, PostContent
from services.platforms.facebook import FacebookAdapter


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
