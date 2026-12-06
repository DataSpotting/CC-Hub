"""A/B tests: pulled whole from the posting app, pooled into lessons only when there is enough."""
import httpx
import pytest

from hub.metrics.db import make_engine
from hub.metrics.insights import abtests as ab
from hub.metrics.web.app import create_app
from tests.metrics.test_puller import FakePosting, post, rows, run
from tests.metrics.test_web import PASSWORD, web_settings


def verdict(winner, *, a=10.0, b=16.0, platform="bluesky", per_follower=True, margin=60, checkpoint=7):
    return {"platform": platform, "checkpoint": checkpoint, "per_follower": per_follower, "winner": winner, "margin_pct": margin,
            "variants": [{"label": "A", "posts": [1], "interactions": 5, "views": None, "followers": 500, "per_1k": a, "comments": 1},
                         {"label": "B", "posts": [2], "interactions": 8, "views": None, "followers": 500, "per_1k": b, "comments": 0}]}


def ab_item(id, *, kind="photo", status="closed", excluded=False, results=None, b_desc="with the photo", posts=(1, 2),
              expectation="B wins"):
    return {
        "id": id, "name": f"Test {id}", "change_kind": kind, "expectation": expectation, "status": status, "excluded": excluded,
        "excluded_reason": "reshared" if excluded else None, "source": "compose",
        "created_at": "2026-10-20T10:00:00+00:00", "closed_at": "2026-10-28T05:00:00+00:00" if status == "closed" else None,
        "verdict": {"platforms": results if results is not None else [verdict("B")], "total": None} if status == "closed" else None,
        "variants": [{"label": "A", "description": "no photo", "published_post_ids": [posts[0]], "waiting_scheduled_post_ids": []},
                     {"label": "B", "description": b_desc, "published_post_ids": [posts[1]],
                      "waiting_scheduled_post_ids": [] if status == "closed" else [77]}],
    }


# ---- the pull --------------------------------------------------------------------------------


async def test_tests_are_pulled_whole_and_replaced(migrated):
    fake = FakePosting()
    fake.posts = [post(1), post(2)]
    fake.tests = [ab_item(1), ab_item(2, status="open")]
    report = await run(migrated, fake)
    assert report.ok and report.tests == 2
    assert await rows(migrated, "SELECT id, status, change_kind FROM ab_test ORDER BY id") == [(1, "closed", "photo"), (2, "open", "photo")]
    assert await rows(migrated, "SELECT label, post_ref FROM ab_test_member WHERE test_id = 1 ORDER BY label") == [("A", "1"), ("B", "2")]
    assert await rows(migrated, "SELECT waiting FROM ab_test_variant WHERE test_id = 2 AND label = 'B'") == [(1,)]
    (result,) = await rows(migrated, "SELECT platform, checkpoint, per_follower, winner, margin_pct FROM ab_test_result")
    assert tuple(result) == ("bluesky", 7, 1, "B", 60)
    assert await rows(migrated, "SELECT label, per_1k FROM ab_test_result_variant ORDER BY label") == [("A", 10), ("B", 16)]

    # Test 2 closes, test 1 is deleted in the posting app: both show on the next pull.
    fake.tests = [ab_item(2, results=[verdict("A")])]
    await run(migrated, fake)
    assert await rows(migrated, "SELECT id, status FROM ab_test") == [(2, "closed")]
    assert await rows(migrated, "SELECT test_id, winner FROM ab_test_result") == [(2, "A")]
    assert await rows(migrated, "SELECT COUNT(*) FROM ab_test_member WHERE test_id = 1") == [(0,)]


async def test_a_posting_app_without_tests_is_not_a_failed_pull(migrated):
    class Older(FakePosting):
        def handle(self, request):
            if request.url.path.endswith("/tests"):
                return httpx.Response(404, json={"detail": "Not Found"})
            return super().handle(request)

    fake = Older()
    fake.posts = [post(1)]
    report = await run(migrated, fake)
    assert report.ok and report.tests == 0  # posts still pulled (twice: new, then the recent window)


async def test_odd_values_are_stored_safely(migrated):
    fake = FakePosting()
    odd = ab_item(5, results=[{**verdict("B"), "margin_pct": "lots", "checkpoint": True,
                                 "variants": [{"label": "B", "per_1k": "nan?", "interactions": 3.5}]}])
    odd["name"] = "x" * 500
    fake.tests = [odd]
    assert (await run(migrated, fake)).ok
    (r,) = await rows(migrated, "SELECT margin_pct, checkpoint FROM ab_test_result")
    assert tuple(r) == (None, None)
    assert await rows(migrated, "SELECT per_1k, interactions FROM ab_test_result_variant") == [(None, None)]
    assert len((await rows(migrated, "SELECT name FROM ab_test"))[0][0]) == 200


# ---- the lessons -------------------------------------------------------------------------------


def make(id, winner, *, kind="photo", platform="bluesky", excluded=False, status="closed", b_desc=None, a=10.0, b=15.0):
    test = ab.Test(id, f"T{id}", kind, None, status, excluded, None, "compose", None, None, None)
    test.versions = [ab.Version("A", "no photo"), ab.Version("B", b_desc or "with the photo")]
    result = ab.Result(platform, 7, True, winner, 50)
    result.scores = [ab.Score("A", 5, 500, a, None, 0), ab.Score("B", 7, 500, b, None, 0)]
    test.results = [result]
    return test


def test_the_sign_test():
    assert ab.sign_test(5, 5) == 1.0
    assert ab.sign_test(9, 1) == pytest.approx(0.0215, abs=1e-4)
    assert ab.sign_test(1, 9) == ab.sign_test(9, 1)
    assert ab.sign_test(0, 0) == 1.0


def test_nothing_is_called_on_too_few_results():
    (lesson,) = ab.by_kind([make(i, "B") for i in range(9)])
    assert (lesson.b_wins, lesson.decided, lesson.verdict) == (9, 9, "too_few")


def test_a_clear_split_is_called_and_a_close_one_is_not():
    tests = [make(i, "B") for i in range(9)] + [make(9, "A", a=15.0, b=10.0)]
    (lesson,) = ab.by_kind(tests)
    assert lesson.verdict == "change_wins" and lesson.tests == 10
    assert lesson.lift == pytest.approx(0.5)  # median of nine +50% and one -33%

    close = [make(i, "B" if i < 6 else "A") for i in range(10)]
    assert ab.by_kind(close)[0].verdict == "no_difference"
    losing = [make(i, "A") for i in range(10)]
    assert ab.by_kind(losing)[0].verdict == "change_loses"


def test_excluded_running_and_undecided_tests_count_for_nothing_but_ties_are_kept():
    tests = [make(1, "B"), make(2, "B", excluded=True), make(3, "B", status="open"), make(4, None), make(5, "tie")]
    (lesson,) = ab.by_kind(tests)
    assert (lesson.tests, lesson.b_wins, lesson.ties, lesson.decided) == (2, 1, 1, 1)


def test_lessons_by_platform_and_by_wording_style():
    tests = [make(1, "B", platform="bluesky"), make(2, "A", platform="mastodon"),
             make(3, "B", kind="wording", b_desc="new wording: as a question (written by gemma3:12b)"),
             make(4, "A", kind="wording", b_desc="new wording: shorter"), make(5, "B", kind="wording", b_desc="my own take")]
    where = {lesson.label: (lesson.b_wins, lesson.a_wins) for lesson in ab.by_kind_and_platform(tests, {"bluesky": "Bluesky", "mastodon": "Mastodon"})}
    assert where["Photo or no photo · Bluesky"] == (1, 0) and where["Photo or no photo · Mastodon"] == (0, 1)
    styles = {lesson.label: lesson.b_wins for lesson in ab.by_style(tests)}
    assert styles == {"As a question": 1, "Shorter": 0, "Own words": 1}


def test_result_lines():
    names = {"bluesky": "Bluesky"}
    assert ab.result_line(make(1, "B").results[0], names) == "Bluesky: B won, +50% per 1k followers (day 7)"
    tie = ab.Result("bluesky", 7, False, "tie", None)
    assert ab.result_line(tie, names) == "Bluesky: a tie (day 7)"


# ---- the page ----------------------------------------------------------------------------------


async def test_the_page_pools_the_pulled_tests(migrated):
    fake = FakePosting()
    fake.posts = [post(i) for i in range(1, 25)]
    fake.tests = ([ab_item(i, posts=(2 * i - 1, 2 * i)) for i in range(1, 10)]
                  + [ab_item(10, results=[verdict("A", a=16.0, b=10.0)], posts=(19, 20))]
                  + [ab_item(11, status="open", posts=(21, 22)), ab_item(12, excluded=True, posts=(23, 24))])
    await run(migrated, fake)

    settings = web_settings(migrated)
    engine = make_engine(settings)
    app = create_app(settings, engine=engine)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            assert (await client.get("/tests")).status_code in (302, 303)  # login first
            await client.post("/login", data={"password": PASSWORD, "next": "/"})
            html = (await client.get("/tests")).text
    finally:
        await engine.dispose()
    assert 'href="/tests" aria-current="page"' in html
    assert "Photo or no photo" in html and "The change wins." in html
    assert "10 finished tests counted, 1 left out by you" in html
    assert "Bluesky: B won, +60% per 1k followers (day 7)" in html and "B wins" in html
    assert "Still running" in html and "1 post still to go out" in html


async def test_the_page_says_when_there_is_nothing_yet(migrated):
    settings = web_settings(migrated)
    engine = make_engine(settings)
    app = create_app(settings, engine=engine)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            await client.post("/login", data={"password": PASSWORD, "next": "/"})
            html = (await client.get("/tests")).text
    finally:
        await engine.dispose()
    assert "No A/B tests yet" in html
