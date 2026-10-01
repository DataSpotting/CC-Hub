"""The page chrome and the Authors / Dashboard / Compose changes."""

from __future__ import annotations

import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )

    transport = ASGITransport(app=app_main.app)
    async with AsyncClient(
        transport=transport, base_url="http://testserver", follow_redirects=False
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_every_page_has_a_sticky_header_with_jump_links(client):
    expected = {
        "/": "#recent",
        "/compose": "#platforms",
        "/quotes": "#add-quotes",
        "/authors": "#filters",
        "/automation": "#turn-on",
    }
    for path, anchor in expected.items():
        html = (await client.get(path)).text
        assert 'class="site-header"' in html, path
        assert 'class="subnav"' in html, path
        assert f'href="{anchor}"' in html, path


async def test_settings_has_the_header_but_no_jump_row(client):
    html = (await client.get("/settings")).text
    assert 'class="site-header"' in html
    assert 'class="subnav"' not in html


async def test_jump_targets_exist_on_each_page(client):
    import re

    for path in ["/", "/compose", "/quotes", "/authors", "/automation"]:
        html = (await client.get(path)).text
        nav = html[html.index('class="subnav"'):]
        nav = nav[: nav.index("</nav>")]
        for anchor in re.findall(r'href="#([^"]+)"', nav):
            assert f'id="{anchor}"' in html, f"{path} jumps to missing #{anchor}"


async def _finished_posts(session, count):
    from app.models import ScheduledPost
    from app.timeutils import utcnow

    for i in range(count):
        session.add(
            ScheduledPost(
                content_type="custom_text",
                custom_text=f"Finished post {i:02d}",
                platforms={"bluesky": {}},
                scheduled_time=utcnow(),
                status="posted",
            )
        )
    await session.commit()


async def test_dashboard_shows_five_finished_posts_until_asked(client, session):
    await _finished_posts(session, 8)

    capped = (await client.get("/")).text
    assert capped.count("Finished post") == 5
    assert "Show all 8" in capped

    full = (await client.get("/", params={"full": "recent"})).text
    assert full.count("Finished post") == 8
    assert "Show latest 5 only" in full


async def test_dashboard_log_is_capped_and_expands(client, session):
    from app.models import PostLog, ScheduledPost
    from app.timeutils import utcnow

    post = ScheduledPost(
        content_type="custom_text", custom_text="x", platforms={"bluesky": {}},
        scheduled_time=utcnow(), status="posted",
    )
    session.add(post)
    await session.commit()
    for i in range(7):
        session.add(
            PostLog(post_id=post.id, platform="bluesky", status="success",
                    attempt_number=1, post_external_id=f"ref-{i}", posted_at=utcnow())
        )
    await session.commit()

    assert (await client.get("/")).text.count("ref-") == 5
    assert (await client.get("/", params={"full": "logs"})).text.count("ref-") == 7


async def test_compose_puts_when_first_and_platforms_in_one_row(client):
    html = (await client.get("/compose")).text
    assert html.index('id="when"') < html.index('id="content"') < html.index('id="platforms"')
    assert 'class="platform-row"' in html
    assert 'class="platform-chip"' in html


async def test_authors_page_has_no_add_form_and_the_route_is_gone(client):
    html = (await client.get("/authors")).text
    assert 'action="/authors/add"' not in html
    response = await client.post("/authors/add", data={"name": "Someone"})
    assert response.status_code in (404, 405)


async def _author(session, name, *, field=None, images=()):
    from app.models import Author, AuthorImage

    row = Author(name=name, field=field)
    session.add(row)
    await session.flush()
    for licence in images:
        session.add(AuthorImage(author_id=row.id, image_path=f"/x/{name}.jpg", license=licence))
    await session.commit()
    return row


async def test_authors_filter_by_field_photo_and_attribution(client, session):
    from app.models import AUTHOR_FIELDS

    await _author(session, "Alpha Credit", field=AUTHOR_FIELDS[0], images=["CC BY-SA 4.0"])
    await _author(session, "Beta Public", field=AUTHOR_FIELDS[1], images=["Public domain"])
    await _author(session, "Gamma Bare")

    async def names(**params):
        html = (await client.get("/authors", params=params)).text
        return {n for n in ("Alpha Credit", "Beta Public", "Gamma Bare") if f">{n}</h2>" in html}

    assert await names() == {"Alpha Credit", "Beta Public", "Gamma Bare"}
    assert await names(field=AUTHOR_FIELDS[0]) == {"Alpha Credit"}
    assert await names(field="none") == {"Gamma Bare"}
    assert await names(photos="yes") == {"Alpha Credit", "Beta Public"}
    assert await names(photos="no") == {"Gamma Bare"}
    assert await names(attribution="required") == {"Alpha Credit"}
    assert await names(attribution="none") == {"Beta Public"}
    # Junk is "no filter", not an error.
    assert await names(attribution="bogus", photos="??", field="zzz") == {
        "Alpha Credit", "Beta Public", "Gamma Bare"
    }


async def test_authors_filter_by_author(client, session):
    a = await _author(session, "Alpha Only")
    await _author(session, "Beta Other")
    html = (await client.get("/authors", params={"author_id": a.id})).text
    assert ">Alpha Only</h2>" in html and ">Beta Other</h2>" not in html


async def test_no_page_repeats_an_element_id(client):
    """A template edit that pasted a section twice once left two
    #card-preview-img on Automation, so the script drove the wrong one."""
    import collections
    import re

    for path in ["/", "/compose", "/quotes", "/authors", "/automation", "/settings"]:
        html = (await client.get(path)).text
        ids = re.findall(r'\sid="([^"]+)"', html)
        dupes = [k for k, v in collections.Counter(ids).items() if v > 1]
        assert not dupes, f"{path} repeats ids {dupes}"
