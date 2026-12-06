"""Version B's wording from Ollama: what it must keep, the correction round, and the endpoints."""

from __future__ import annotations

import json

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from hub.posting.config import settings
from hub.posting.models import PostTestVariant
from hub.posting.services import ab_wording, ollama

POST = "Austin rents rose 4.5% in October [link 1] #Austin @kut.org https://example.com/data"
TAGS = {"models": [
    {"name": "llama3.1:8b", "details": {"families": ["llama"]}},
    {"name": "nomic-embed-text:latest", "details": {"families": ["nomic-bert"]}},
    {"name": "gemma3:12b", "details": {"families": ["gemma3"]}},
]}


def fake_ollama(replies: list[str], seen: list | None = None):
    def handler(request: httpx.Request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        body = json.loads(request.content)
        if seen is not None:
            seen.append(body)
        return httpx.Response(200, json={"message": {"content": json.dumps({"text": replies.pop(0)})}})
    return httpx.MockTransport(handler)


@pytest.fixture(autouse=True)
def ollama_on(monkeypatch):
    monkeypatch.setattr(settings, "ollama_url", "http://pc.local:11434")
    monkeypatch.setattr(settings, "ollama_model", "gemma3:12b")


async def test_embedding_models_are_not_offered():
    assert await ollama.models(fake_ollama([])) == ["gemma3:12b", "llama3.1:8b"]


async def test_the_configured_model_is_used_unless_another_is_picked():
    assert await ollama.pick_model(None, fake_ollama([])) == "gemma3:12b"
    assert await ollama.pick_model("llama3.1:8b", fake_ollama([])) == "llama3.1:8b"
    with pytest.raises(ollama.OllamaUnavailable, match="does not have"):
        await ollama.pick_model("mistral", fake_ollama([]))


async def test_a_good_rewrite_is_taken_as_it_is():
    seen = []
    good = "Did your rent go up? Austin rents rose 4.5% in October [link 1] #Austin @kut.org https://example.com/data"
    text, model = await ab_wording.rewrite(POST, "question", platform="bluesky", model=None,
                                           transport=fake_ollama([good], seen))
    assert text == good and model == "gemma3:12b"
    (asked,) = seen
    assert "question" in asked["messages"][1]["content"] and "300 characters" in asked["messages"][0]["content"]
    assert asked["options"]["num_predict"] > 0, "a model must never generate without end"


async def test_a_rewrite_that_drops_a_link_gets_one_correction_round():
    seen = []
    dropped = "Austin rents rose 4.5% in October! #Austin @kut.org"
    fixed = "Austin rents jumped 4.5% in October [link 1] #Austin @kut.org https://example.com/data"
    text, _ = await ab_wording.rewrite(POST, "urgent", platform="bluesky", model=None,
                                       transport=fake_ollama([dropped, fixed], seen))
    assert text == fixed and len(seen) == 2
    assert "dropped links https://example.com/data" in seen[1]["messages"][-1]["content"]
    assert "link markers" in seen[1]["messages"][-1]["content"]


async def test_two_bad_rewrites_are_refused_not_patched():
    with pytest.raises(ValueError, match="could not keep to the rules"):
        await ab_wording.rewrite(POST, "shorter", platform="bluesky", model=None,
                                 transport=fake_ollama(["Rents up.", "Rents up a lot."]))


def test_what_a_rewrite_must_keep():
    assert ab_wording.problems(POST, POST, "bluesky") == ["it was the same as A"]
    assert "it dropped numbers 4.5%" in ab_wording.problems(POST, POST.replace("4.5%", "a lot"), None)
    assert any("longer than Bluesky" in p for p in ab_wording.problems(POST, POST + " x" * 200, "bluesky"))


async def test_a_pc_that_is_off_is_said_plainly():
    def refuse(request):
        raise httpx.ConnectError("no route")
    with pytest.raises(ollama.OllamaUnavailable, match="Is the PC on"):
        await ollama.models(httpx.MockTransport(refuse))


# --- endpoints and Compose ---------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main.scheduler_service, "register", lambda *a: None)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver",
                           follow_redirects=False) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def _route_ollama_through(monkeypatch, transport):
    real = ollama._client
    monkeypatch.setattr(ollama, "_client", lambda timeout=None, _t=None: real(timeout, transport))


async def test_the_endpoints_need_the_login(engine, monkeypatch):
    from hub.posting import main as app_main

    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver") as c:
        assert (await c.get("/api/ab/models")).status_code == 401
        assert (await c.post("/api/ab/rewrite", json={})).status_code == 401


async def test_rewrite_endpoint_and_its_refusals(client, monkeypatch):
    good = "Did your rent go up? " + POST
    _route_ollama_through(monkeypatch, fake_ollama([good]))
    answer = await client.post("/api/ab/rewrite", json={"text": POST, "style": "question", "platform": "bluesky"})
    assert answer.status_code == 200 and answer.json() == {"text": good, "model": "gemma3:12b", "style": "As a question"}
    assert (await client.post("/api/ab/rewrite", json={"text": POST, "style": "nonsense"})).status_code == 400
    assert (await client.post("/api/ab/rewrite", json={"text": "", "style": "hook"})).status_code == 400
    models = await client.get("/api/ab/models")
    assert models.json() == {"models": ["gemma3:12b", "llama3.1:8b"], "default": "gemma3:12b"}

    monkeypatch.setattr(settings, "ollama_url", "")
    off = await client.post("/api/ab/rewrite", json={"text": POST, "style": "hook"})
    assert off.status_code == 503 and "OLLAMA_URL" in off.json()["error"]


async def test_compose_shows_the_writer_only_with_ollama_set(client, monkeypatch):
    assert 'id="ab-write"' in (await client.get("/compose")).text
    monkeypatch.setattr(settings, "ollama_url", "")
    assert 'id="ab-write"' not in (await client.get("/compose")).text


async def test_a_written_b_records_its_style_and_model(client, session):
    await client.post("/compose", data={
        "content_type": "custom_text", "platforms": "bluesky", "scheduled_time": "2099-01-05T09:00",
        "custom_text": "Rents rose again", "ab_test": "on", "ab_change": "wording",
        "ab_text": "Did your rent go up again?", "ab_style": "question", "ab_model": "gemma3:12b",
    })
    await session.rollback()
    b = (await session.execute(select(PostTestVariant).where(PostTestVariant.label == "B"))).scalars().one()
    assert b.description == "new wording: as a question (written by gemma3:12b)"
