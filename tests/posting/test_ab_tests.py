"""A/B tests: grouping posts into versions, comparing them fairly, closing, finding by link."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import settings
from app.models import (
    AccountSnapshot,
    EngagementSnapshot,
    PostComment,
    PostTest,
    PostTestMember,
    PublishedPost,
    ScheduledPost,
)
from services import ab_tests

T0 = datetime(2026, 10, 5, 9, 0)
NOW = T0 + timedelta(days=9)


async def _post(session, platform="bluesky", *, at=T0, external_id=None, permalink=None, post_id=None, origin="system"):
    row = PublishedPost(
        platform=platform, external_id=external_id or f"{platform}-{at.isoformat()}-{post_id}",
        permalink=permalink, posted_at=at, text_sent="hello", status="live", origin=origin, post_id=post_id,
    )
    session.add(row)
    await session.flush()
    return row


def _reading(row, checkpoint, likes, *, reposts=0, replies=0, views=None):
    return EngagementSnapshot(
        published_post_id=row.id, platform=row.platform, checkpoint=checkpoint,
        fetched_at=row.posted_at + timedelta(days=checkpoint), likes=likes, reposts=reposts,
        replies=replies, quotes=0, views=views,
    )


async def _test(session, posts_by_label, *, kind="photo"):
    test = await ab_tests.create_test(
        session, name="Photo test", change_kind=kind, expectation="B wins",
        variants=[(label, f"version {label}") for label in posts_by_label], now=T0,
    )
    for label, rows in posts_by_label.items():
        await ab_tests.add_published(session, test, label, [r.id for r in rows])
    await session.commit()
    return await ab_tests.load_test(session, test.id)


# --- comparing ---------------------------------------------------------------------------


async def test_versions_are_compared_per_1k_followers_at_day_7(session):
    a = await _post(session, at=T0)
    b = await _post(session, at=T0 + timedelta(hours=4))
    session.add_all([
        _reading(a, 7, 10), _reading(b, 7, 14, reposts=2),
        _reading(a, 1, 99),  # a day-1 reading is never compared with day 7
        AccountSnapshot(platform="bluesky", day=date(2026, 10, 5), taken_at=T0, followers=500),
        PostComment(published_post_id=b.id, platform="bluesky", external_id="c1", own=False, fetched_at=T0),
        PostComment(published_post_id=b.id, platform="bluesky", external_id="c2", own=True, fetched_at=T0),
    ])
    await session.commit()
    test = await _test(session, {"A": [a], "B": [b]})

    comparison = await ab_tests.compare(session, test)
    (bluesky,) = comparison.platforms
    assert bluesky.checkpoint == 7 and bluesky.per_follower
    va, vb = bluesky.variants
    assert (va.interactions, vb.interactions) == (10, 16)
    assert (va.per_1k, vb.per_1k) == (20.0, 32.0)
    assert bluesky.winner == "B" and bluesky.margin == 60
    assert vb.comments == 1, "the account's own replies are not what others said"
    assert comparison.ready


async def test_the_same_age_for_every_post_or_none(session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=3))
    # A was first read at day 15 (found late); B has 7 and 15: compared at 15.
    session.add_all([_reading(a, 15, 3), _reading(b, 7, 1), _reading(b, 15, 2)])
    await session.commit()
    test = await _test(session, {"A": [a], "B": [b]})
    (bluesky,) = (await ab_tests.compare(session, test)).platforms
    assert bluesky.checkpoint == 15 and bluesky.winner == "A"

    c = await _post(session, "mastodon")
    d = await _post(session, "mastodon", at=T0 + timedelta(hours=3))
    session.add_all([_reading(c, 7, 3), _reading(d, 30, 9)])
    await session.commit()
    test2 = await _test(session, {"A": [c], "B": [d]})
    comparison = await ab_tests.compare(session, test2)
    assert comparison.platforms[0].checkpoint is None and not comparison.ready


async def test_without_follower_counts_raw_interactions_are_compared(session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    session.add_all([_reading(a, 7, 5), _reading(b, 7, 5)])
    await session.commit()
    (bluesky,) = (await ab_tests.compare(session, await _test(session, {"A": [a], "B": [b]}))).platforms
    assert not bluesky.per_follower and bluesky.winner == "tie"


async def test_only_posts_on_the_same_platform_are_compared(session):
    a = await _post(session, "bluesky")
    b = await _post(session, "mastodon")
    session.add_all([_reading(a, 7, 5), _reading(b, 7, 9)])
    await session.commit()
    comparison = await ab_tests.compare(session, await _test(session, {"A": [a], "B": [b]}))
    assert comparison.platforms == [] and sorted(comparison.unmatched) == ["A", "B"]
    assert not comparison.ready


async def test_a_total_only_when_every_version_went_to_the_same_platforms(session):
    rows = {}
    for label, hours in (("A", 0), ("B", 4)):
        rows[label] = [await _post(session, p, at=T0 + timedelta(hours=hours)) for p in ("bluesky", "mastodon")]
    for label, likes in (("A", 2), ("B", 5)):
        session.add_all([_reading(r, 7, likes) for r in rows[label]])
    await session.commit()
    comparison = await ab_tests.compare(session, await _test(session, rows))
    assert comparison.total is not None and comparison.total.winner == "B"
    assert [v.interactions for v in comparison.total.variants] == [4, 10]

    lone = await _post(session, "bluesky", at=T0 + timedelta(hours=8))
    session.add(_reading(lone, 7, 1))
    await session.commit()
    uneven = await _test(session, {"A": rows["A"], "B": [lone]})
    assert (await ab_tests.compare(session, uneven)).total is None


async def test_a_post_still_to_go_out_counts_once_it_is_sent(session):
    scheduled = ScheduledPost(content_type="custom_text", custom_text="B", platforms={"bluesky": {}},
                              scheduled_time=T0 + timedelta(hours=4), status="pending")
    session.add(scheduled)
    a = await _post(session)
    session.add(_reading(a, 7, 3))
    await session.flush()
    test = await ab_tests.create_test(session, name="t", change_kind="link", expectation=None,
                                      variants=[("A", None), ("B", None)], now=T0)
    await ab_tests.add_published(session, test, "A", [a.id])
    await ab_tests.add_scheduled(session, test, "B", scheduled.id)
    await session.commit()
    test = await ab_tests.load_test(session, test.id)
    comparison = await ab_tests.compare(session, test)
    assert comparison.waiting == 1 and not comparison.ready

    scheduled.status = "posted"
    b = await _post(session, at=T0 + timedelta(hours=4), post_id=scheduled.id)
    session.add(_reading(b, 7, 6))
    await session.commit()
    comparison = await ab_tests.compare(session, await ab_tests.load_test(session, test.id))
    assert comparison.waiting == 0 and comparison.ready and comparison.platforms[0].winner == "B"


# --- closing -------------------------------------------------------------------------------


async def test_a_test_closes_itself_once_it_can_be_compared(session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    session.add(_reading(a, 7, 4))
    await session.commit()
    test = await _test(session, {"A": [a], "B": [b]})
    assert await ab_tests.close_due(session, NOW) == []

    session.add(_reading(b, 7, 8))
    await session.commit()
    assert await ab_tests.close_due(session, NOW) == [test.id]
    await session.rollback()
    stored = await session.get(PostTest, test.id)
    assert stored.status == "closed" and stored.closed_at == NOW
    assert stored.verdict["platforms"][0]["winner"] == "B"
    assert ab_tests.summary_lines(stored.verdict, {"bluesky": "Bluesky"}) == [
        "Bluesky: B won, +100% interactions (day 7)"
    ]


async def test_a_test_that_never_gets_readings_closes_without_a_verdict(session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    test = await _test(session, {"A": [a], "B": [b]})
    assert await ab_tests.close_due(session, T0 + timedelta(days=30)) == []
    assert await ab_tests.close_due(session, T0 + timedelta(days=46)) == [test.id]
    await session.rollback()
    stored = await session.get(PostTest, test.id)
    assert stored.verdict["note"] and stored.verdict["platforms"][0]["winner"] is None


# --- rules -----------------------------------------------------------------------------------


async def test_one_post_is_in_one_version_of_a_test(session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    test = await _test(session, {"A": [a], "B": [b]})
    await ab_tests.add_published(session, test, "B", [a.id])  # moved, not doubled
    await session.commit()
    members = (await session.execute(select(PostTestMember).where(PostTestMember.test_id == test.id))).scalars().all()
    assert len(members) == 2
    with pytest.raises(ab_tests.TestError):
        await ab_tests.create_test(session, name="x", change_kind="nonsense", expectation=None,
                                   variants=[("A", None), ("B", None)], now=T0)
    with pytest.raises(ab_tests.TestError):
        await ab_tests.create_test(session, name="x", change_kind="photo", expectation=None,
                                   variants=[("A", None)], now=T0)


async def test_at_most_two_tests_run_on_a_platform(session):
    for n in range(2):
        a = await _post(session, at=NOW - timedelta(days=1, hours=n))
        b = await _post(session, at=NOW - timedelta(days=1, hours=n, minutes=30))
        await _test(session, {"A": [a], "B": [b]})
    assert await ab_tests.running_on(session, "bluesky", NOW) == 2
    with pytest.raises(ab_tests.TestError, match="already has 2 tests running"):
        await ab_tests.check_room(session, ["bluesky"], NOW)
    await ab_tests.check_room(session, ["mastodon"], NOW)
    # A week on, they no longer count as running.
    assert await ab_tests.running_on(session, "bluesky", NOW + timedelta(days=8)) == 0


# --- finding a post by its link ----------------------------------------------------------------


def _row(platform, external_id, permalink=None):
    return PublishedPost(platform=platform, external_id=external_id, permalink=permalink, posted_at=T0)


@pytest.mark.parametrize("url,expected", [
    ("https://bsky.app/profile/me.bsky.social/post/3kabc123xyz", "at://did:plc:me/app.bsky.feed.post/3kabc123xyz"),
    ("https://mastodon.social/@me/113456789012345", "113456789012345"),
    ("https://www.threads.com/@me/post/DAbCdEfGhIj?xmt=1", "1789"),
    ("https://www.instagram.com/p/CxYz12345ab/", "1790"),
])
def test_a_link_matches_its_post(url, expected):
    rows = [
        _row("x", "at://did:plc:me/app.bsky.feed.post/3kabc123xyz", "https://bsky.app/profile/did:plc:me/post/3kabc123xyz"),
        _row("x", "113456789012345", "https://mastodon.social/@me/113456789012345"),
        _row("x", "1789", "https://www.threads.net/@me/post/DAbCdEfGhIj"),
        _row("x", "1790", "https://www.instagram.com/p/CxYz12345ab/"),
        _row("x", "other", "https://bsky.app/profile/me.bsky.social/post/3kother999"),
    ]
    assert ab_tests.match_link(rows, url).external_id == expected


def test_a_facebook_page_id_never_matches_every_post():
    rows = [_row("facebook", "111222333_444555666"), _row("facebook", "111222333_777888999")]
    assert ab_tests.match_link(rows, "https://www.facebook.com/111222333/posts/777888999").external_id.endswith("999")
    assert ab_tests.match_link(rows, "https://www.facebook.com/111222333/posts/000000001") is None


async def test_a_link_off_the_connected_platforms_is_refused(session):
    for url in ("not a link", "ftp://bsky.app/x", "https://example.com/post/1", "https://10.0.0.1/x"):
        with pytest.raises(ab_tests.TestError):
            await ab_tests.platform_of_link(session, url)
    assert await ab_tests.platform_of_link(session, "https://www.threads.com/@me/post/X") == "threads"


async def test_a_post_not_stored_yet_is_listed_from_the_account(session, monkeypatch):
    from services.platforms import registry
    from services.platforms.base import RemotePost

    asked = []

    class FakeBluesky:
        display_name = "Bluesky"
        supports_metrics = True

        def __init__(self, creds):
            pass

        def has_credentials(self):
            return True

        async def list_recent(self, since, max_pages=5):
            asked.append(since)
            return [RemotePost(external_id="at://did:plc:me/app.bsky.feed.post/3knew12345",
                               posted_at=T0, text="made by hand",
                               url="https://bsky.app/profile/did:plc:me/post/3knew12345")]

        async def close(self):
            pass

    async def no_reading(*args, **kwargs):
        return None

    from services import engagement_service

    monkeypatch.setitem(registry.ADAPTERS, "bluesky", FakeBluesky)
    monkeypatch.setattr(engagement_service, "read_one", no_reading)
    post = await ab_tests.find_by_link(session, "https://bsky.app/profile/me.bsky.social/post/3knew12345", NOW)
    assert post.origin == "manual" and post.text_sent == "made by hand" and asked
    # Found again without asking the platform.
    again = await ab_tests.find_by_link(session, "https://bsky.app/profile/me.bsky.social/post/3knew12345", NOW)
    assert again.id == post.id and len(asked) == 1

    with pytest.raises(ab_tests.TestError, match="not found"):
        await ab_tests.find_by_link(session, "https://bsky.app/profile/me.bsky.social/post/3kmissing99", NOW)


# --- pages and export ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from app import main as app_main
    from app import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(security.settings, "admin_password_hash", security.hash_password("test-pw"))
    monkeypatch.setattr(settings, "metrics_api_token", "metrics-test-token-0123456789")
    async with AsyncClient(transport=ASGITransport(app=app_main.app), base_url="http://testserver") as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


async def test_a_test_is_started_from_ticked_results_and_shown(client, session):
    from app.timeutils import utcnow

    now = utcnow()
    a = await _post(session, at=now - timedelta(days=2))
    b = await _post(session, at=now - timedelta(days=2) + timedelta(hours=4))
    await session.commit()

    results = (await client.get("/results")).text
    assert 'form="test-pick"' in results and "Start an A/B test" in results

    form = (await client.get(f"/tests/new?pp={a.id}&pp={b.id}")).text
    assert f'name="v_{a.id}"' in form and "What do you expect" in form
    assert 'href="#test"' in form and 'id="test"' in form and 'id="versions"' in form

    refused = await client.post("/tests", data={"name": "x", "change_kind": "photo", "pp": [a.id, b.id],
                                                f"v_{a.id}": "A", f"v_{b.id}": "A"})
    assert refused.status_code == 303 and "at+least+two+versions" in refused.headers["location"]
    assert f"pp={a.id}" in refused.headers["location"]

    made = await client.post("/tests", data={
        "name": "Photo or not", "change_kind": "photo", "expectation": "The photo wins",
        "desc_A": "no photo", "desc_B": "photo", "pp": [a.id, b.id], f"v_{a.id}": "A", f"v_{b.id}": "B",
    })
    assert made.status_code == 303 and made.headers["location"].startswith("/tests/")
    page = (await client.get(made.headers["location"].split("?")[0])).text
    assert "Photo or not" in page and "The photo wins" in page and "Add a post by its link" in page

    test = await session.scalar(select(PostTest).where(PostTest.name == "Photo or not"))
    third = await _post(session, at=now - timedelta(days=1))
    await session.commit()
    added = await client.post("/tests/add-posts", data={"test_id": test.id, "label": "B", "pp": [third.id]})
    assert "Added+1+post" in added.headers["location"]

    assert "Photo or not" in (await client.get("/tests")).text
    assert 'href="/tests"' in (await client.get("/")).text


async def test_excluding_closing_reopening_and_deleting(client, session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    session.add_all([_reading(a, 7, 1), _reading(b, 7, 3)])
    await session.commit()
    test = await _test(session, {"A": [a], "B": [b]})
    test_id, a_id = test.id, a.id  # read now: a rollback below expires the rows

    saved = await client.post(f"/tests/{test_id}/update", data={
        "name": "Renamed", "change_kind": "wording", "expectation": "", "desc_A": "plain", "desc_B": "a question",
        "excluded": "on", "excluded_reason": "Reshared by a big account",
    })
    assert "Saved" in saved.headers["location"]
    await session.rollback()
    stored = await session.get(PostTest, test_id)
    assert stored.excluded and stored.excluded_reason == "Reshared by a big account" and stored.change_kind == "wording"

    await client.post(f"/tests/{test_id}/close")
    await session.rollback()
    assert (await session.get(PostTest, test_id)).status == "closed"
    page = (await client.get(f"/tests/{test_id}")).text
    assert "B won" in page
    # Excluded: not on the dashboard, not in the lessons.
    assert "Renamed" not in (await client.get("/")).text
    assert "No finished tests yet" in (await client.get("/tests")).text

    await client.post(f"/tests/{test_id}/reopen")
    await session.rollback()
    assert (await session.get(PostTest, test_id)).verdict is None
    await client.post(f"/tests/{test_id}/delete")
    await session.rollback()
    assert await session.get(PostTest, test_id) is None
    assert await session.get(PublishedPost, a_id) is not None, "deleting a test never touches its posts"


async def test_the_dashboard_shows_a_test_that_just_closed(client, session):
    from app.timeutils import utcnow

    now = utcnow()
    a = await _post(session, at=now - timedelta(days=8))
    b = await _post(session, at=now - timedelta(days=8) + timedelta(hours=4))
    session.add_all([_reading(a, 7, 2), _reading(b, 7, 6)])
    await session.commit()
    test = await _test(session, {"A": [a], "B": [b]})
    await ab_tests.close_due(session, now)
    html = (await client.get("/")).text
    assert "A/B test results" in html and "Photo test" in html and "B won" in html
    assert f"/tests/{test.id}" in html


async def test_adding_by_link_reports_a_failure_plainly(client, session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    test = await _test(session, {"A": [a], "B": [b]})
    answer = await client.post(f"/tests/{test.id}/link", data={"url": "https://example.com/x", "label": "B"})
    assert answer.status_code == 303 and "not+on+a+platform" in answer.headers["location"]


async def test_the_export_lists_tests_with_their_posts(client, session):
    a = await _post(session)
    b = await _post(session, at=T0 + timedelta(hours=4))
    session.add_all([_reading(a, 7, 1), _reading(b, 7, 3)])
    await session.commit()
    test = await _test(session, {"A": [a], "B": [b]})
    await ab_tests.close_due(session, NOW)
    auth = {"Authorization": "Bearer metrics-test-token-0123456789"}
    assert (await client.get("/api/export/tests")).status_code == 401
    body = (await client.get("/api/export/tests", headers=auth)).json()
    (item,) = body["items"]
    assert item["id"] == test.id and item["change_kind"] == "photo" and item["status"] == "closed"
    assert [v["published_post_ids"] for v in item["variants"]] == [[a.id], [b.id]]
    assert item["verdict"]["platforms"][0]["winner"] == "B"
    assert item["expectation"] == "B wins" and item["excluded"] is False


def test_lessons_pool_counted_tests_by_what_they_changed():
    from app.routes.tests import pooled

    def made(kind, winner, excluded=False):
        return PostTest(name="t", change_kind=kind, status="closed", excluded=excluded,
                        verdict={"platforms": [{"winner": winner}]})

    rows = pooled([made("photo", "B"), made("photo", "B"), made("photo", "A"), made("photo", "B", True),
                   made("wording", "tie")])
    assert rows[0] == {"kind": "photo", "label": "Photo or no photo", "tests": 3, "wins": {"A": 1, "B": 2}, "ties": 0}
    assert rows[1]["ties"] == 1
