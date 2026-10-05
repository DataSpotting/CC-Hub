"""Bluesky's link card: the link as a preview under the post, costing nothing.

Bluesky's servers never fetch a link for a post -- the card is data the
poster attaches -- so the adapter looks it up the way the app does. Both the
preview service and the page are faked here; nothing reaches the network.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from services import posting_service
from services.platforms.base import PostContent, PostResult
from services.platforms.bluesky import CARD_SERVICE, BlueskyAdapter
from services.platforms.facebook import FacebookAdapter
from services.platforms.mastodon import MastodonAdapter

LINK = "https://www.npr.org/2026/10/02/budget-deal"
PAGE = b"""<html><head><title>Fallback title</title>
<meta property="og:title" content="Congress passes budget deal">
<meta property="og:description" content="A two-year deal averts a shutdown.">
<meta property="og:image" content="/img/capitol.jpg">
</head><body>...</body></html>"""
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "pic.png"
    Image.new("RGB", (20, 20), (10, 20, 30)).save(path)
    return path


class FakeClient:
    """The few calls the adapter makes on a logged-in atproto client."""

    def __init__(self):
        self.posts = []
        self.blobs = []

    async def upload_blob(self, data):
        from atproto_client.models.blob_ref import BlobRef

        self.blobs.append(data)
        return SimpleNamespace(blob=BlobRef(mime_type="image/jpeg", size=len(data),
                                            ref={"$link": f"blob{len(self.blobs)}"}))

    async def send_post(self, text, embed=None, langs=None, reply_to=None):
        self.posts.append({"text": text, "embed": embed, "reply_to": reply_to})
        return SimpleNamespace(uri=f"at://did:x/app.bsky.feed.post/{len(self.posts)}",
                               cid=f"cid{len(self.posts)}")


def adapter_with(monkeypatch, handler):
    adapter = BlueskyAdapter({"handle": "me.bsky.social", "app_password": "x"})
    adapter.card_transport = httpx.MockTransport(handler)
    client = FakeClient()

    async def logged_in():
        return client, SimpleNamespace(handle="me.bsky.social")

    monkeypatch.setattr(adapter, "_client", logged_in)
    return adapter, client


def _text(sent) -> str:
    return sent if isinstance(sent, str) else sent.build_text()


# --- where the link goes ---


def test_bluesky_puts_the_link_in_a_card_and_not_the_text():
    content = PostContent(text="Congress passed a deal.", link=LINK)
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert shaped.link_placement == "card"
    assert shaped.content.card_link == LINK
    assert LINK not in shaped.content.text


def test_with_photos_the_link_goes_in_the_first_reply(image):
    content = PostContent(text="Congress passed a deal.", link=LINK, image_paths=[image])
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    assert shaped.link_placement == "comment"
    assert shaped.content.card_link is None and shaped.content.link is None


def test_a_platform_without_cards_keeps_its_own_placement():
    content = PostContent(text="Hi.", link=LINK)
    mastodon = posting_service.shape_for_platform(content, MastodonAdapter({}), {"link_placement": "card"})
    assert mastodon.link_placement == "post" and LINK in mastodon.content.text
    facebook = posting_service.shape_for_platform(content, FacebookAdapter({}), {"link_placement": "card"})
    assert facebook.link_placement == "comment"


def test_the_link_costs_bluesky_nothing():
    text = "x" * 295
    content = PostContent(text=text, link=LINK)
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {})
    BlueskyAdapter({}).validate(shaped.content, shaped.options)  # 295 + link would be over 300


def test_an_explicit_post_placement_still_puts_it_in_the_text():
    content = PostContent(text="Hi.", link=LINK)
    shaped = posting_service.shape_for_platform(content, BlueskyAdapter({}), {"link_placement": "post"})
    assert shaped.link_placement == "post" and LINK in shaped.content.text


# --- the card itself ---


async def test_the_card_comes_from_bluesky_s_preview_service(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if str(request.url).startswith(CARD_SERVICE):
            return httpx.Response(200, json={
                "error": "", "title": "Budget deal", "description": "Averts a shutdown.",
                "image": "https://cardyb.bsky.app/v1/image?url=x",
            })
        if "cardyb.bsky.app/v1/image" in str(request.url):
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(500)

    adapter, client = adapter_with(monkeypatch, handler)
    await adapter.post(PostContent(text="Congress passed a deal.", headline="Congress passes budget deal",
                                   card_link=LINK))

    [sent] = client.posts
    external = sent["embed"].external
    assert external.uri == LINK
    assert external.title == "Congress passes budget deal"  # the curator's headline wins
    assert external.description == "Averts a shutdown."
    assert external.thumb.size == len(JPEG) and client.blobs == [JPEG]
    assert LINK not in _text(sent["text"])
    assert not any(url.startswith(LINK) for url in seen)  # the page itself was not needed


async def test_without_the_preview_service_the_page_s_tags_are_read(monkeypatch):
    def handler(request):
        url = str(request.url)
        if url.startswith(CARD_SERVICE):
            return httpx.Response(502)
        if url == LINK:
            return httpx.Response(200, content=PAGE, headers={"content-type": "text/html"})
        if url == "https://www.npr.org/img/capitol.jpg":
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    adapter, client = adapter_with(monkeypatch, handler)
    await adapter.post(PostContent(text="Deal.", card_link=LINK))

    external = client.posts[0]["embed"].external
    assert external.title == "Congress passes budget deal"
    assert external.description == "A two-year deal averts a shutdown."
    assert external.thumb is not None and client.blobs == [JPEG]


async def test_a_card_that_cannot_be_looked_up_still_goes_out(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no route", request=request)

    adapter, client = adapter_with(monkeypatch, handler)
    result = await adapter.post(PostContent(text="Deal.", headline="Budget deal", card_link=LINK))

    assert result.external_id
    external = client.posts[0]["embed"].external
    assert (external.title, external.description, external.thumb) == ("Budget deal", "", None)


async def test_an_oversized_or_non_image_thumbnail_is_left_off(monkeypatch):
    def handler(request):
        if str(request.url).startswith(CARD_SERVICE):
            return httpx.Response(200, json={"title": "T", "image": "https://img.test/a"})
        return httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"})

    adapter, client = adapter_with(monkeypatch, handler)
    await adapter.post(PostContent(text="Deal.", card_link=LINK))
    assert client.posts[0]["embed"].external.thumb is None
    assert client.blobs == []


# --- the reply, when photos took the embed ---


async def test_the_link_reply_answers_the_post(monkeypatch):
    adapter, client = adapter_with(monkeypatch, lambda r: httpx.Response(500))
    result = PostResult(external_id="at://did:x/app.bsky.feed.post/1",
                        response={"uri": "at://did:x/app.bsky.feed.post/1", "cid": "cid1"})

    reply_uri = await adapter.add_link_comment(result, LINK)

    [reply] = client.posts
    # Shown as a tidy label; the link facet still opens the whole address.
    assert _text(reply["text"]) == "npr.org/2026/10/02/budget-deal"
    facets = reply["text"].build_facets()
    assert facets[0].features[0].uri == LINK
    assert reply["reply_to"].parent.uri == "at://did:x/app.bsky.feed.post/1"
    assert reply["reply_to"].root.cid == "cid1"
    assert reply_uri
