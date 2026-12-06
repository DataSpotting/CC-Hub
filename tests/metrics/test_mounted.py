"""The dashboard mounted under /metrics, as the hub runs it: every address keeps the prefix."""
import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Mount

from hub.metrics.db import make_engine
from hub.metrics.web import app as web_app
from hub.metrics.web.app import create_app
from tests.hub.links import stray_links
from tests.metrics.dashboard_seed import NOW, seed
from tests.metrics.test_web import FakeGoogle, fake_posting, web_settings

PREFIX = "/metrics"


@pytest.fixture
async def mounted(migrated, monkeypatch):
    monkeypatch.setattr(web_app, "now_utc", lambda: NOW)
    s = web_settings(migrated, posting_app_url="/", curator_app_url="/curator")
    seed(s)
    engine = make_engine(s)
    app = create_app(s, engine=engine, youtube_transport=httpx.MockTransport(FakeGoogle().handle),
                     posting_transport=httpx.MockTransport(fake_posting))
    hub = Starlette(routes=[Mount(PREFIX, app=app)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hub), base_url="http://localhost") as client:
        yield client
    await engine.dispose()


@pytest.mark.parametrize("path", ["/", "/?period=all&by=quarter", "/videos", "/videos/vShort1", "/posts",
                                  "/posts?platform=mastodon&period=7", "/retention", "/titles", "/brief",
                                  "/eras", "/comments", "/tests", "/shows", "/admin"])
async def test_pages_link_only_inside_the_prefix(mounted, path):
    r = await mounted.get(PREFIX + path)
    assert r.status_code == 200, r.text[:300]
    # The header's links to the other two parts, and the hub's logout, are the only ones that leave.
    assert stray_links(r.text, PREFIX, allowed=("/", "/results", "/tests", "/curator/", "/logout")) == [], path
    assert 'href="/" rel="noopener">Posting' in r.text and 'href="/curator/" rel="noopener">Curator' in r.text
    assert f'href="{PREFIX}/static/app.css?v=' in r.text


async def test_form_redirects_stay_under_the_prefix(mounted):
    r = await mounted.post(PREFIX + "/admin/pull", data={"source": "youtube"})
    assert r.status_code == 303 and r.headers["location"].startswith(PREFIX + "/admin")


async def test_a_message_goes_before_the_anchor_so_the_page_shows_it(mounted):
    r = await mounted.post(PREFIX + "/admin/pull", data={"source": "youtube"})
    location = r.headers["location"]
    assert location.startswith(PREFIX + "/admin?msg=") and location.endswith("#pulls")
