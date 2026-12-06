"""The curator mounted under /curator, as the hub runs it: every address keeps the prefix."""
from __future__ import annotations

import httpx
import pytest_asyncio
from starlette.applications import Starlette
from starlette.routing import Mount

from tests.curator.conftest import make_article, make_source
from tests.hub.links import stray_links

PREFIX = "/curator"
ORIGIN = {"origin": "http://127.0.0.1:8001"}


@pytest_asyncio.fixture
async def mounted(web):
    # ``web`` has made the app ready (scheduler, no Ollama, the test database).
    from hub.curator.web import app

    hub = Starlette(routes=[Mount(PREFIX, app=app)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub),
                                 base_url="http://127.0.0.1:8001") as client:
        yield client


async def test_pages_link_only_inside_the_prefix(mounted, session):
    source = await make_source(session)
    await make_article(session, source)
    for page in ("/", "/sources", "/posts", "/ratings", "/trends", "/search"):
        r = await mounted.get(PREFIX + page)
        assert r.status_code == 200, page
        # Leaving the part on purpose: the hub's login, posting's home in the header,
        # posting's Compose page, where memes and quote cards are made, and the scripts the
        # hub keeps one copy of in posting's static folder (image_drop.js).
        stray = stray_links(r.text, PREFIX, allowed=("/logout", "/"))
        assert [a for a in stray if not a.startswith(("/compose?", "/static/js/image_drop.js?"))] == [], page
        assert f'href="{PREFIX}/static/curator.css?v=' in r.text
        assert f'data-root="{PREFIX}"' in r.text


async def test_static_files_are_served_under_the_prefix(mounted):
    r = await mounted.get(PREFIX + "/static/curator.css")
    assert r.status_code == 200 and "text/css" in r.headers["content-type"]


async def test_redirects_stay_under_the_prefix(mounted):
    r = await mounted.post(PREFIX + "/sources/add", data={"name": "", "source_type": "rss"}, headers=ORIGIN)
    assert r.status_code == 303
    assert r.headers["location"].startswith(PREFIX + "/sources?")


async def test_a_back_address_already_prefixed_is_not_prefixed_twice(mounted):
    # Forms carry the page's own address back (``next``); in the hub that already has the prefix.
    r = await mounted.post(PREFIX + "/ratings/999999/manual", headers=ORIGIN,
                           data={"next": PREFIX + "/ratings?q=x"})
    assert r.status_code == 303
    assert r.headers["location"].startswith(PREFIX + "/ratings")
    assert not r.headers["location"].startswith(PREFIX + PREFIX)


async def test_the_part_still_answers_at_the_root_on_its_own(web):
    r = await web.get("/sources")
    assert r.status_code == 200
    assert stray_links(r.text, "") == []
    assert 'href="/static/curator.css?v=' in r.text
