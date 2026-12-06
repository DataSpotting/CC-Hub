"""R2, where Threads and Instagram fetch photos from: the signing, the names, upload and
delete. Only ever against fakes: no test reaches Cloudflare."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from PIL import Image

from hub.posting.config import settings
from hub.posting.services import r2
from hub.posting.services.platforms import meta_graph
from hub.posting.services.platforms.base import PlatformError

EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@pytest.fixture
def bucket(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    for name, value in (("r2_account_id", "acct"), ("r2_bucket", "hub-photos"),
                        ("r2_access_key_id", "AKID"), ("r2_secret_access_key", "secret"),
                        ("r2_public_url", "https://media.example.com/")):
        monkeypatch.setattr(settings, name, value)
    photo = settings.generated_dir / "post-7.jpg"
    Image.new("RGB", (20, 20)).save(photo)
    return photo


def test_the_signature_matches_awss_published_example():
    """AWS's own worked example of a signed GET (S3 docs, "Example: GET Object"): if this
    matches, the signing is right, whatever R2 then says."""
    headers = r2.signed_headers(
        "GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"Range": "bytes=0-9"}, EMPTY,
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1", now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert headers["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_nothing_is_set_up_by_default():
    assert not r2.configured() and not settings.media_is_public


def test_a_public_address_must_be_https(bucket, monkeypatch):
    assert r2.configured()
    monkeypatch.setattr(settings, "r2_public_url", "http://media.example.com")
    assert not r2.configured()


def test_names_are_stable_unguessable_and_keep_the_kind(bucket, monkeypatch):
    name = r2.object_name(bucket)
    assert name == r2.object_name(bucket) and name.endswith(".jpg") and len(name) == 36
    assert "post-7" not in name
    monkeypatch.setattr(settings, "r2_secret_access_key", "another")
    assert r2.object_name(bucket) != name
    assert r2.public_url(bucket) == f"https://media.example.com/{r2.object_name(bucket)}"


async def test_an_upload_is_a_signed_put_to_the_bucket(bucket):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    url = await r2.put(bucket, transport=httpx.MockTransport(handler))

    request = seen[0]
    assert request.method == "PUT"
    assert str(request.url) == (
        f"https://acct.r2.cloudflarestorage.com/hub-photos/{r2.object_name(bucket)}")
    assert request.headers["content-type"] == "image/jpeg"
    assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKID/")
    assert "/auto/s3/aws4_request" in request.headers["authorization"]
    assert request.content == bucket.read_bytes()
    assert url == r2.public_url(bucket)


async def test_a_refused_upload_says_so(bucket):
    with pytest.raises(r2.R2Error, match="HTTP 403"):
        await r2.put(bucket, transport=httpx.MockTransport(lambda r: httpx.Response(403)))


async def test_a_delete_never_raises(bucket):
    def handler(request):
        if request.url.path.endswith(r2.object_name(bucket)):
            raise httpx.ConnectError("down")
        return httpx.Response(204)

    other = bucket.with_name("post-8.jpg")
    assert await r2.delete([bucket, other], transport=httpx.MockTransport(handler)) == 1


async def test_meta_gets_the_r2_address_once_uploaded(bucket, monkeypatch):
    uploaded = []

    async def put(path, *, transport=None):
        uploaded.append(path)
        return r2.public_url(path)

    monkeypatch.setattr(r2, "put", put)
    assert await meta_graph.fetchable_url(bucket) == r2.public_url(bucket)
    assert uploaded == [bucket.resolve()]


async def test_a_failed_upload_can_be_retried(bucket, monkeypatch):
    async def put(path, *, transport=None):
        raise r2.R2Error("R2 could not be reached (ConnectError).")

    monkeypatch.setattr(r2, "put", put)
    with pytest.raises(PlatformError) as caught:
        await meta_graph.fetchable_url(bucket)
    assert caught.value.retryable and not caught.value.invalid_content


async def test_an_upload_is_never_made_public(bucket):
    upload = settings.uploads_dir / "private.jpg"
    Image.new("RGB", (20, 20)).save(upload)
    assert meta_graph.public_url_for(upload) is None
    with pytest.raises(PlatformError):
        await meta_graph.fetchable_url(upload)
