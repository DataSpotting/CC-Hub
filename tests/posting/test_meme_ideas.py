"""Meme ideas from Ollama: only real two-box templates, checked, with one retry."""

from __future__ import annotations

import json

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from hub.posting.config import settings
from hub.posting.services import meme_catalog, meme_ideas, ollama


def _template(source, tid, name, boxes=2):
    return meme_catalog.Template(source=source, id=tid, name=name, boxes=boxes, url=f"https://i.imgflip.com/{tid}.jpg")


TEMPLATES = [
    _template("imgflip", "181913649", "Drake Hotline Bling"),
    _template("imgflip", "87743020", "Two Buttons"),
    _template("imgflip", "112126428", "Distracted Boyfriend", boxes=3),
    _template("memegen", "drake", "Drake Hotline Bling"),
    _template("memegen", "fine", "This is Fine"),
]


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(settings, "ollama_url", "http://pc.local:11434")
    monkeypatch.setattr(settings, "ollama_model", "gemma3:12b")

    async def fake_catalog(**kwargs):
        cache = meme_catalog._Cache()
        cache.templates = {t.key: t for t in TEMPLATES}
        return cache

    monkeypatch.setattr(meme_catalog, "catalog", fake_catalog)


def fake_ollama(*replies, seen=None):
    queue = list(replies)

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma3:12b", "details": {}}]})
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": json.dumps(queue.pop(0))}})

    return httpx.MockTransport(handler)


def test_the_shortlist_is_two_box_templates_one_per_name_imgflip_first():
    names = [(t.source, t.name) for t in meme_ideas.shortlist(TEMPLATES)]
    assert names == [("imgflip", "Drake Hotline Bling"), ("imgflip", "Two Buttons"), ("memegen", "This is Fine")]


async def test_ideas_use_only_listed_templates():
    seen = []
    reply = {"ideas": [
        {"template": "drake hotline bling", "top": "Paying rent", "bottom": "Paying rent 4.5% more"},
        {"template": "Galaxy Brain", "top": "made up", "bottom": "not on the list"},
        {"template": "This is Fine", "top": "", "bottom": "Austin renters in October"},
        {"template": "Two Buttons", "top": "", "bottom": ""},
    ]}
    ideas, model = await meme_ideas.suggest("Austin rents rose 4.5% in October", transport=fake_ollama(reply, seen=seen))
    assert model == "gemma3:12b"
    assert [(i["template"]["name"], i["template"]["source"]) for i in ideas] == [
        ("Drake Hotline Bling", "imgflip"), ("This is Fine", "memegen")]
    assert ideas[0]["template"]["image"] == "/api/memes/catalog/imgflip/181913649/image"
    prompt = seen[0]["messages"]
    assert "Distracted Boyfriend" not in prompt[1]["content"], "a three-box template is never offered"
    assert "never put words in a real person's mouth" in prompt[0]["content"]


async def test_a_reply_with_no_listed_template_gets_one_more_try_then_a_refusal():
    bad = {"ideas": [{"template": "Galaxy Brain", "top": "a", "bottom": "b"}]}
    good = {"ideas": [{"template": "Two Buttons", "top": "Rent", "bottom": "Also rent"}]}
    ideas, _ = await meme_ideas.suggest("Rents", transport=fake_ollama(bad, good))
    assert ideas[0]["template"]["name"] == "Two Buttons"
    with pytest.raises(ValueError, match="did not pick templates from the list"):
        await meme_ideas.suggest("Rents", transport=fake_ollama(bad, bad))


async def test_captions_are_trimmed_to_size():
    long = {"ideas": [{"template": "Two Buttons", "top": "x " * 200, "bottom": "ok"}]}
    (idea,), _ = await meme_ideas.suggest("Rents", transport=fake_ollama(long))
    assert len(idea["top"]) <= meme_ideas.MAX_CAPTION


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver") as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_the_ideas_endpoint(client, monkeypatch):
    real = ollama._client
    monkeypatch.setattr(ollama, "_client", lambda timeout=None, _t=None: real(
        timeout, fake_ollama({"ideas": [{"template": "Two Buttons", "top": "Rent", "bottom": "More rent"}]})))
    answer = await client.post("/api/memes/ideas", json={"text": "Austin rents rose"})
    assert answer.status_code == 200 and answer.json()["ideas"][0]["bottom"] == "More rent"
    assert (await client.post("/api/memes/ideas", json={"text": ""})).status_code == 400
    monkeypatch.setattr(settings, "ollama_url", "")
    assert (await client.post("/api/memes/ideas", json={"text": "x"})).status_code == 503


async def test_the_maker_offers_ideas_only_with_ollama(client, monkeypatch):
    assert 'id="mm-ideas-go"' in (await client.get("/compose")).text
    monkeypatch.setattr(settings, "ollama_url", "")
    assert 'id="mm-ideas-go"' not in (await client.get("/compose")).text
