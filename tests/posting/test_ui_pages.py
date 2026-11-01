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


async def test_every_page_has_a_sticky_header_with_jump_links(client, session):  # session: start from a clean database, /metrics/digest redirects once one is stored
    expected = {
        "/": "#recent",
        "/compose": "#content",
        "/settings": "#card-appearance",
        "/quotes": "#add-quotes",
        "/authors": "#filters",
        "/automation": "#schedules",
        "/automation/new": "#schedule",
        "/posts": "#scheduled",
        "/posts/calendar": "#calendar",
        "/library": "#photos",
        "/results": "#posts",
        "/metrics": "#kpis",
        "/metrics/top": "#top",
        "/metrics/failures": "#failed",
        "/metrics/digest": "#summary",
    }
    for path, anchor in expected.items():
        html = (await client.get(path)).text
        assert 'class="site-header"' in html, path
        assert 'class="subnav"' in html, path
        assert f'href="{anchor}"' in html, path


async def test_jump_targets_exist_on_each_page(client, session):  # session: start from a clean database, /metrics/digest redirects once one is stored
    import re

    for path in ["/", "/compose", "/posts", "/posts/calendar", "/quotes", "/authors", "/library", "/automation", "/automation/new", "/results", "/metrics", "/metrics/top", "/metrics/failures", "/metrics/digest", "/settings"]:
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


async def test_compose_keeps_platforms_and_their_fields_in_the_post_block(client):
    html = (await client.get("/compose")).text
    assert html.index('id="when"') < html.index('id="content"')
    # One block: chips first, then the message, then the per-platform boxes,
    # then the images -- no separate "Where to send it" card to scroll to.
    assert 'id="platforms"' not in html
    order = [html.index(x) for x in (
        'id="content"', 'id="platform-list"', 'id="custom_text"',
        'id="platform-details"', 'id="images"',
    )]
    assert order == sorted(order)
    assert 'class="platform-grid"' in html
    # The limit is in the chip itself, where the live count goes.
    assert 'data-counter="bluesky" data-limit="300"' in html


async def test_every_platform_chip_has_an_icon(client):
    import re

    html = (await client.get("/compose")).text
    chips = re.findall(r'<label class="platform-chip".*?</label>', html, flags=re.S)
    assert len(chips) >= 6
    for chip in chips:
        assert "<svg" in chip, chip[:80]


async def test_platform_fields_are_grouped_into_one_box_per_platform(client):
    import re

    html = (await client.get("/compose")).text
    boxes = dict(
        re.findall(
            r'<div class="detail-box" data-detail-platform="(\w+)"[^>]*>(.*?)\n    </div>\n',
            html, flags=re.S,
        )
    )
    # All of Reddit's inputs, the title included, live in Reddit's box ...
    for name in ("opt__reddit__subreddit", "opt__reddit__flair_id", "custom_headline"):
        assert f'name="{name}"' in boxes["reddit"]
    assert 'name="opt__instagram__description"' in boxes["instagram"]
    assert 'name="opt__mastodon__visibility"' in boxes["mastodon"]
    assert 'name="opt__mastodon__spoiler_text"' in boxes["mastodon"]
    assert 'name="opt__threads__topic_tag"' in boxes["threads"]
    # ... and nothing leaks across platforms.
    assert "reddit" not in boxes["instagram"]
    # Platforms with nothing to ask get no box. Nothing is ticked, so the
    # group starts hidden.
    assert "bluesky" not in boxes and "facebook" not in boxes
    assert 'id="platform-details" hidden' in html


async def test_automation_uses_the_same_grouped_boxes(client):
    html = (await client.get("/automation/new")).text
    assert 'class="platform-grid"' in html
    assert 'data-detail-platform="reddit"' in html
    assert html.index('id="platform-list"') < html.index('id="platform-details"')


async def test_static_files_are_linked_with_a_version(client):
    """nginx caches /static/ for a week; an unversioned URL keeps the old CSS."""
    import re

    for path in ["/", "/compose", "/authors", "/automation"]:
        html = (await client.get(path)).text
        assert re.search(r'/static/app\.css\?v=\d+', html), path
    assert re.search(r'/static/js/card_style\.js\?v=\d+', (await client.get("/compose")).text)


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


async def test_no_page_repeats_an_element_id(client, session):  # session: start from a clean database, /metrics/digest redirects once one is stored
    """A template edit that pasted a section twice once left two
    #card-preview-img on Automation, so the script drove the wrong one."""
    import collections
    import re

    for path in ["/", "/compose", "/posts", "/posts/calendar", "/quotes", "/authors", "/library", "/automation", "/automation/new", "/results", "/metrics", "/metrics/top", "/metrics/failures", "/metrics/digest", "/settings"]:
        html = (await client.get(path)).text
        ids = re.findall(r'\sid="([^"]+)"', html)
        dupes = [k for k, v in collections.Counter(ids).items() if v > 1]
        assert not dupes, f"{path} repeats ids {dupes}"


async def test_automation_is_two_blocks_mirroring_compose(client):
    """Turn it on, how often and time slots share one card; the platforms sit in
    the what-gets-posted card, as on Compose, with no card of their own."""
    html = (await client.get("/automation/new")).text
    assert 'id="platforms"' not in html
    for old in ('id="turn-on"', 'id="how-often"', 'id="time-slots"'):
        assert old not in html
    schedule_end = html.index('id="what-posts"')
    schedule = html[html.index('id="schedule"'):schedule_end]
    # The three options sit side by side in one grid, with save/preview below it.
    grid = schedule[schedule.index('class="schedule-grid"'):schedule.index('id="preview-btn"')]
    assert grid.count('class="schedule-col"') == 3
    for name in ('name="enabled"', 'name="frequency"', 'name="slots"'):
        assert name in grid, name
    assert 'id="preview-btn"' not in grid.split('id="slot-empty"')[0]
    for name in ('name="enabled"', 'name="frequency"', 'name="slots"', 'id="preview-btn"'):
        assert name in schedule, name
    what = html[schedule_end:]
    order = [what.index(x) for x in (
        'id="platform-list"', 'id="content_type"', 'id="cooldown_days"',
        'id="platform-details"', 'id="card-style-block"',
    )]
    assert order == sorted(order)
    # Whose quotes is its own card, ahead of what and where.
    assert html.index('id="who"') < schedule_end


async def test_the_photo_editor_is_on_compose_and_the_edit_page(client, session):
    from datetime import timedelta

    from app.models import ScheduledPost
    from app.timeutils import utcnow

    post = ScheduledPost(
        content_type="custom_text", custom_text="x", platforms={"bluesky": {}},
        scheduled_time=utcnow() + timedelta(days=1), status="pending",
    )
    session.add(post)
    await session.commit()
    for path in ("/compose", f"/posts/{post.id}/edit"):
        html = (await client.get(path)).text
        assert 'id="image-editor"' in html, path
        assert "js/image_editor.js" in html, path
        assert "editable: true" in html, path


def test_the_photo_editor_builds_no_html_from_strings():
    """Its text is typed by the operator and file names come from their computer."""
    from pathlib import Path

    from app.config import PROJECT_ROOT

    import re

    for name in ("image_editor.js", "meme_maker.js", "image_drop.js", "thread_editor.js", "post_extras.js"):
        source = Path(PROJECT_ROOT, "static/js", name).read_text()
        assert not re.search(r"\.(innerHTML|outerHTML)\s*\+?=|insertAdjacentHTML", source), name


async def test_the_meme_maker_offers_pictures_and_text_boxes_up_front(client):
    """Adding a text box or another picture is a button above the preview, and
    the lists for them come right after the picture choice, not at the foot of
    a long side panel."""
    page = (await client.get("/compose")).text
    for needed in ('id="mm-add-text"', 'id="mm-add-image"', 'id="mm-layers"', 'id="mm-layer-file"',
                   'id="mm-add-layer-lib"'):
        assert needed in page, needed
    assert page.index('id="mm-add-things"') < page.index('id="mm-layout"')
    assert page.index('id="mm-add-text"') < page.index('id="mm-canvas"')
    edit_free = (await client.get("/compose")).text.count('id="mm-add-text"')
    assert edit_free == 1, "ids must stay unique"


async def test_the_header_links_to_the_metrics_app_and_the_curator_only_when_set(client, monkeypatch):
    from app.templating import templates

    assert "Metrics ↗" not in (await client.get("/settings")).text
    monkeypatch.setitem(templates.env.globals, "metrics_url", "http://192.168.1.208:8002")
    monkeypatch.setitem(templates.env.globals, "curator_url", "http://192.168.1.208:8001")
    html = (await client.get("/settings")).text
    assert 'href="http://192.168.1.208:8002/"' in html and 'href="http://192.168.1.208:8001/"' in html
