"""How well a video's opening holds: read from the stored retention curves."""
from datetime import date, datetime

import pytest

from hub.metrics.insights import youtube as yti
from tests.metrics.test_web import login, site  # noqa: F401 (the fixture)

CURVE = [(i / 100, 1.0 - i / 200) for i in range(1, 101)]  # 99.5% at 1%, falling to 50% at the end


def test_the_curve_is_read_between_its_points_and_never_outside_it():
    assert yti.watch_at(CURVE, 0.10) == pytest.approx(0.95)
    assert yti.watch_at(CURVE, 0.105) == pytest.approx(0.9475)
    assert yti.watch_at(CURVE, 0.005) is None and yti.watch_at(CURVE, 1.2) is None and yti.watch_at([], 0.5) is None


def test_each_kind_is_judged_at_its_own_early_moment():
    video = yti.opening_hold(CURVE, "video", 600)  # 30 s of 600 is 5% through
    assert video["seconds"] == 30 and video["at_seconds"] == pytest.approx(97.5) and video["at_ratio"] == pytest.approx(95)
    short = yti.opening_hold(CURVE, "short", 30)  # 3 s of 30 is 10% through
    assert short["seconds"] == 3 and short["at_seconds"] == pytest.approx(95)
    tiny = yti.opening_hold(CURVE, "video", 20)  # too short to be judged at 30 s
    assert tiny["at_seconds"] is None and tiny["at_ratio"] == pytest.approx(95)
    assert yti.opening_hold(None, "video", 600) is None


def test_the_best_and_weakest_openings_are_named_only_with_enough_videos():
    videos, curves = [], {}
    for n in range(12):
        videos.append({"id": n, "key": f"v{n}", "title": f"T{n}", "kind": "video", "duration": 600, "published": datetime(2026, 1, 1),
                       "views": 1000, "views_28": 100 * n, "avp": 50.0, "likes": 1, "comments": 0, "shares": 0, "subs": 0})
        curves[n] = [(r, w * (0.5 + n / 20)) for r, w in CURVE]  # a later video holds better, and has more views
    table = yti.opening_table(curves, videos, "video", date(2026, 11, 1))
    assert table["ranked"] and table["key"] == "at_seconds"
    assert [r["key"] for r in table["best"]][:2] == ["v11", "v10"] and table["weakest"][0]["key"] == "v0"
    assert table["link"]["words"] == "a strong link: a better opening is higher"
    few = yti.opening_table({0: curves[0]}, videos[:1], "video", date(2026, 11, 1))
    assert not few["ranked"] and few["weakest"] == [] and few["link"]["rho"] is None
    assert yti.opening_table(curves, videos, "short", date(2026, 11, 1)) is None


async def test_the_pages_show_the_opening(site):  # noqa: F811
    client, *_ = site
    await login(client)
    retention = (await client.get("/retention")).text
    assert "How well the opening holds" in retention and "still has" in retention
    video = (await client.get("/videos/vShort1")).text
    assert "still watching at 3 s" in video and "at 10% through" in video
