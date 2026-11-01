"""The analysis moved from the posting app: the numbers that could drift, and the pages."""
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text as sql

from cypher_metrics.insights import emotions, posts as ps, text
from test_web import login, scalar, site  # noqa: F401  (site is a fixture)

TZ = ZoneInfo("America/Chicago")


def row(id, platform="bluesky", likes=1, read=True, hour=10, words="", **over):
    when = datetime(2026, 10, 20, hour)
    base = dict(id=id, platform=platform, posted_at=when, local=when, text=words, permalink=None,
                kind=ps.Kind("custom_text", "Text post"), author_field=None, image_count=0, topic=None, read=read,
                likes=likes if read else None, reposts=0 if read else None, replies=0 if read else None,
                quotes=0 if read else None, views=None, saves=None, reach=None)
    return ps.PostRow(**{**base, **over})


def test_a_score_is_against_the_platforms_own_usual_and_an_unread_post_has_none():
    rows = [row(1, likes=2), row(2, likes=4), row(3, likes=6), row(4, "facebook", likes=100), row(5, "facebook", likes=300),
            row(6, read=False)]
    ps.score_posts(rows)
    assert [r.score for r in rows[:3]] == [0.5, 1.0, 1.5]  # bluesky's median is 4
    assert rows[3].score == 0.5 and rows[4].score == 1.5  # facebook's is 200: big numbers, same scores
    assert rows[5].interactions is None and rows[5].score is None  # not read is not zero


def test_a_platform_whose_usual_is_zero_falls_back_to_its_mean():
    rows = [row(1, likes=0), row(2, likes=0), row(3, likes=6)]
    ps.score_posts(rows)
    assert [r.score for r in rows] == [0, 0, 3.0]


def test_a_heatmap_cell_with_one_scored_post_is_never_called_best():
    rows = [row(1, likes=50, hour=9), row(2, likes=2, hour=14), row(3, likes=3, hour=14), row(5, likes=4, hour=14),
            row(4, likes=1, hour=20)]
    ps.score_posts(rows)
    times = ps.best_times(rows)
    tuesday = 1  # Oct 20, 2026
    assert times["cells"][(tuesday, 9)]["thin"] and [(c["weekday"], c["hour"]) for c in times["top"]] == [(tuesday, 14)]
    assert times["cells"][(tuesday, 20)]["thin"] and times["posts"] == 5


def test_the_emotional_read_hears_negation_and_reasons_need_three_posts():
    assert emotions.dominant(emotions.read("I am not happy at all")) == emotions.NEUTRAL
    assert emotions.dominant(emotions.read("I am so afraid and terrified")) == "fear"
    assert emotions.dominant(emotions.read("I am not afraid")) == emotions.NEUTRAL
    feats = [text.features_of(text="photo", format_label="Text post", author_field=None, image_count=1, hour=9, weekday=0)
             for _ in range(2)]
    table = text.groups([(feats[0], 3.0), (feats[1], 3.0), (text.features_of(text="x", format_label="Quote card", author_field=None,
                                                                              image_count=0, hour=20, weekday=3), 0.5)])
    assert text.reasons(feats[0], table) == []  # two good posts are not a pattern


async def test_posts_are_loaded_from_the_copy_with_their_latest_reading_and_removed_ones_left_out(site):  # noqa: F811
    client, s, engine, seeded = site
    async with engine.begin() as conn:
        await conn.execute(sql("UPDATE content_item SET availability = 'removed' WHERE external_id = 'bluesky-0'"))
        await conn.execute(sql("UPDATE content_item SET external_id = 'dryrun-1' WHERE external_id = 'bluesky-1'"))
    async with engine.connect() as conn:
        rows = await ps.load_posts(conn, datetime(2026, 1, 1), datetime(2027, 1, 1), TZ)
    keys = {r.permalink for r in rows}
    assert "https://bluesky.example/p/0" not in keys and "https://bluesky.example/p/1" not in keys
    fb = next(r for r in rows if r.permalink == "https://facebook.example/p/3")
    assert fb.reach == 4 * 40 * 7 and fb.likes == (3 % 5) * 7 + 1 + 2  # the 7-day reading, not the 1-day one
    assert {r.kind.label for r in rows} >= {"Thread", "Quote card", "Text + photo"}
    assert all(r.topic == "Labor" for r in rows if r.platform == "threads")


async def test_the_posts_page_narrows_by_what_is_clicked(site):  # noqa: F811
    client, *_ = site
    await login(client)
    page = (await client.get("/posts?period=90")).text
    for expected in ("Best times to post", "Post types", "Emotions", "What works", "Hashtags", "Threads topics", "#labor"):
        assert expected in page
    assert "&lt;i&gt;again&lt;/i&gt;" in page and "<i>again</i>" not in page
    cell = (await client.get("/posts?period=90&weekday=4&hour=11")).text
    assert "Narrowed to:" in cell and "11 am ✕" in cell
    assert (await client.get("/posts?period=90&platform=facebook&metric=reach")).status_code == 200
    angry = (await client.get("/posts?period=90&emotion=anger&sort=newest")).text
    assert "Angry ✕" in angry or "angry ✕" in angry
    for odd in ("/posts?weekday=99&hour=x&emotion=bogus&tone=bad", "/posts?period=all&format=thread", "/posts?era=999"):
        assert (await client.get(odd)).status_code == 200


async def test_the_weekly_brief_lists_weeks_and_opens_one(site):  # noqa: F811
    client, *_ = site
    await login(client)
    listing = (await client.get("/brief")).text
    assert "Weekly brief" in listing
    first = await scalar(site[2], "SELECT MIN(published_at) FROM content_item c JOIN account a ON a.id = c.account_id "
                                  "WHERE a.external_id LIKE 'posting:%'")
    assert first is not None
    week = (await client.get("/brief/2026-10-19")).text
    assert "Week of Oct 19 – 25, 2026" in week and "Best posts" in week
    assert (await client.get("/brief/not-a-week")).status_code == 404


async def test_the_header_links_to_the_other_two_apps(site):  # noqa: F811
    client, *_ = site
    await login(client)
    page = (await client.get("/")).text
    assert 'href="https://post.cypherreport.com/"' in page and 'href="http://192.168.1.208:8001/"' in page
