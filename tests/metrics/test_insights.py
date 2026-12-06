"""The analysis moved from the posting app: the numbers that could drift, and the pages."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text as sql

from hub.metrics.insights import emotions, text
from hub.metrics.insights import posts as ps
from tests.metrics.test_web import login, scalar, site  # noqa: F401  (site is a fixture)

TZ = ZoneInfo("America/Chicago")


def row(id, platform="bluesky", likes=1, read=True, hour=10, words="", **over):
    when = datetime(2026, 10, 20, hour)
    base = dict(id=id, platform=platform, posted_at=when, local=when, text=words, permalink=None,
                kind=ps.Kind("custom_text", "Text post"), author_field=None, image_count=0, topic=None, read=read,
                likes=likes if read else None, reposts=0 if read else None, replies=0 if read else None,
                quotes=0 if read else None, views=None, saves=None, reach=None)
    return ps.PostRow(**{**base, **over})


def history(platform, values, end=datetime(2026, 10, 19), cp=7, first_id=1000):
    """Readings for earlier posts on ``platform``, one a day up to ``end``: what is "usual"."""
    return {first_id + i: (platform, end - timedelta(days=len(values) - 1 - i), {cp: v}) for i, v in enumerate(values)}


def readings_of(rows, cp=7):
    return {r.id: (r.platform, r.posted_at, {cp: r.interactions}) for r in rows if r.read}


def test_a_score_is_against_the_platforms_own_usual_before_it_and_an_unread_post_has_none():
    rows = [row(1, likes=2), row(2, likes=4), row(3, likes=6), row(4, "facebook", likes=100), row(5, "facebook", likes=300),
            row(6, read=False)]
    readings = {**history("bluesky", [2, 4, 4, 4, 6]), **history("facebook", [100, 200, 200, 300, 400], first_id=2000),
                **readings_of(rows)}
    ps.score_posts(rows, readings)
    assert [r.score for r in rows[:3]] == [0.5, 1.0, 1.5]  # bluesky's usual before them is 4
    assert rows[3].score == 0.5 and rows[4].score == 1.5  # facebook's is 200: big numbers, same scores
    assert rows[5].interactions is None and rows[5].score is None  # not read is not zero
    assert rows[0].checkpoint == 7 and rows[0].early == 2


def test_the_usual_is_the_90_days_before_at_the_same_checkpoint_and_needs_five_posts():
    post = row(1, likes=10)
    long_ago = history("bluesky", [100] * 5, end=datetime(2026, 6, 1))  # more than 90 days before: not counted
    day_one = history("bluesky", [1] * 5, cp=1, first_id=3000)  # another checkpoint: not counted
    ps.score_posts([post], {**long_ago, **day_one, **readings_of([post])})
    assert post.score is None  # nothing to compare with
    ps.score_posts([post], {**history("bluesky", [5, 5, 5, 5]), **readings_of([post])})
    assert post.score is None  # four is too few
    ps.score_posts([post], {**long_ago, **history("bluesky", [5, 5, 5, 5, 5]), **readings_of([post])})
    assert post.score == 2.0
    later = history("bluesky", [1] * 5, end=datetime(2026, 12, 1), first_id=4000)  # after it: never its usual
    ps.score_posts([post], {**history("bluesky", [5] * 5), **later, **readings_of([post])})
    assert post.score == 2.0


def test_a_post_is_scored_on_its_latest_checkpoint_reading():
    post = row(1, likes=99)
    readings = {**history("bluesky", [2] * 5, cp=1), **history("bluesky", [10] * 5, cp=30, first_id=5000),
                1: ("bluesky", post.posted_at, {1: 4, 30: 30})}
    ps.score_posts([post], readings)
    assert (post.checkpoint, post.early, post.score) == (30, 30, 3.0)
    ps.score_posts([post], readings, min_cp=31)
    assert post.score is None


def test_a_platform_whose_usual_is_zero_falls_back_to_its_mean():
    rows = [row(1, likes=0), row(2, likes=0), row(3, likes=6)]
    ps.score_posts(rows, {**history("bluesky", [0, 0, 0, 0, 6]), **readings_of(rows)})
    assert [r.score for r in rows] == [0, 0, 5.0]  # the mean before them is 1.2


def test_saves_are_interactions():
    assert row(1, likes=2, saves=3).interactions == 5 and row(2, likes=2).interactions == 2


def test_a_heatmap_cell_is_shaded_from_three_posts_and_called_best_from_ten():
    rows = [row(i, hour=9, score=5.0) for i in range(9)] + [row(20 + i, hour=14, score=1.0) for i in range(10)] \
        + [row(40 + i, hour=20, score=9.0) for i in range(2)]
    times = ps.best_times(rows)
    tuesday = 1  # Oct 20, 2026
    assert not times["cells"][(tuesday, 9)]["thin"] and times["cells"][(tuesday, 20)]["thin"]
    assert [(c["weekday"], c["hour"]) for c in times["top"]] == [(tuesday, 14)]  # the only one with ten
    morning = next(b for b in times["bands"] if b["label"] == "morning")
    assert morning["thin"] and not morning["best"]  # nine scored posts
    assert next(b for b in times["bands"] if b["label"] == "afternoon")["best"] and times["posts"] == 21


def test_the_day_is_four_6_hour_bands():
    assert [text.time_band(h) for h in (0, 5, 6, 11, 12, 17, 18, 23)] == [
        "night", "night", "morning", "morning", "afternoon", "afternoon", "evening", "evening"]


def test_the_emotional_read_hears_negation_and_reasons_need_ten_posts():
    assert emotions.dominant(emotions.read("I am not happy at all")) == emotions.NEUTRAL
    assert emotions.dominant(emotions.read("I am so afraid and terrified")) == "fear"
    assert emotions.dominant(emotions.read("I am not afraid")) == emotions.NEUTRAL

    def feat(image_count, hour):
        return text.features_of(text="photo", format_label="Text post", author_field=None, image_count=image_count,
                                hour=hour, weekday=0)

    poor = [(text.features_of(text="x", format_label="Quote card", author_field=None, image_count=0, hour=20, weekday=3), 0.5)] * 10
    nine = text.groups([(feat(1, 9), 3.0)] * 9 + poor)
    assert text.reasons(feat(1, 9), nine) == []  # nine good posts are not a pattern
    ten = text.groups([(feat(1, 9), 3.0)] * 10 + poor)
    assert any("with a photo" in r for r in text.reasons(feat(1, 9), ten))


def test_author_card_and_link_are_features():
    f = text.features_of(text="x", format_label="Quote card", author_field=None, image_count=1, hour=9, weekday=0,
                         author_name="Maya Angelou", card_layout="overlay", link=ps.link_label(1, "comment"))
    assert f.values["author"] == "Maya Angelou" and f.values["card"] == "photo behind the words"
    assert f.values["link"] == "a link in the first comment"
    assert ps.link_label(0, None) == "no link" and ps.link_label(2, None) == "a link (where not recorded)"
    assert ps.link_label(None, None) is None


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
    for expected in ("Best times to post", "Post types", "Emotions", "What works", "Hashtags", "Threads topics", "#labor",
                     "Interaction mix", "When the interactions come in", "How often to post", "Per 1,000 followers"):
        assert expected in page
    assert "&lt;i&gt;again&lt;/i&gt;" in page and "<i>again</i>" not in page
    cell = (await client.get("/posts?period=90&weekday=4&hour=11")).text
    assert "Narrowed to:" in cell and "11 am ✕" in cell
    assert (await client.get("/posts?period=90&platform=facebook&metric=reach")).status_code == 200
    angry = (await client.get("/posts?period=90&emotion=anger")).text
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
    # The hub's own parts: posting at the root, the curator under /curator.
    assert 'href="/"' in page and 'href="/curator/"' in page


def test_pace_is_each_posts_share_by_day_1_7_15_and_30_and_adds_up():
    t = datetime(2026, 10, 1)
    readings = {i: ("bluesky", t, {1: 6, 7: 8, 15: 9, 30: 10}) for i in range(10)}
    readings[50] = ("bluesky", t, {1: 0, 7: 5, 15: 4, 30: 10})  # a like taken back is held at its highest
    readings[60] = ("bluesky", t, {7: 5, 30: 10})  # not read at every age: left out
    readings[70] = ("mastodon", t, {1: 1, 7: 1, 15: 1, 30: 1})
    (blue, masto) = ps.pace(readings)
    assert blue["platform"] == "bluesky" and blue["posts"] == 11 and not blue["thin"]
    assert abs(sum(blue["shares"]) - 1) < 1e-9
    assert blue["shares"][0] == (0.6 * 10 + 0) / 11 and blue["shares"][2] == (0.1 * 10 + 0) / 11
    assert masto["thin"] and masto["shares"] == [1, 0, 0, 0]


def test_frequency_groups_a_platforms_days_by_how_many_posts_went_out():
    def at(id, platform, day, score, likes=4):
        return row(id, platform, likes=likes, score=score, local=datetime(2026, 10, day, 9), posted_at=datetime(2026, 10, day, 14))

    rows = [at(1, "bluesky", 1, 1.0), at(2, "bluesky", 2, 2.0), at(3, "bluesky", 2, 0.5), at(4, "mastodon", 2, 3.0),
            at(5, "bluesky", 3, 1.0), at(6, "bluesky", 3, 1.0), at(7, "bluesky", 3, 1.0), at(8, "bluesky", 3, 1.0)]
    one, two, more = ps.frequency(rows)
    assert (one["days"], one["posts"], one["score"]) == (2, 2, 2.0)  # bluesky on the 1st, mastodon on the 2nd
    assert (two["days"], two["score"], two["per_day"]) == (1, 1.25, 8.0)
    assert (more["days"], more["posts"], more["per_day"]) == (1, 4, 16.0) and more["thin"]


def test_a_threads_opening_post_share_is_the_median_over_threads():
    rows = [row(1, likes=10, parts=3, head=5), row(2, likes=10, parts=2, head=2), row(3, likes=10, parts=2, head=8),
            row(4, likes=10, head=None, parts=2), row(5, likes=10)]
    opening = ps.thread_opening(rows)
    assert opening["share"] == 0.5 and opening["threads"] == 3 and opening["thin"]
    assert ps.thread_opening([row(9, likes=3)]) is None


def test_per_1000_followers_uses_that_days_count_and_a_merged_post_adds_up():
    from datetime import date

    follow = {"bluesky": [(date(2026, 10, 18), 1000), (date(2026, 10, 21), 2000)], "facebook": [(date(2026, 10, 1), 500)]}
    rows = [row(1, likes=4, sched=7), row(2, "facebook", likes=10, sched=7), row(3, "mastodon", likes=3)]
    ps.attach_followers(rows, follow)
    assert rows[0].per_k == 4.0  # the 18th's count: the latest on or before the 20th
    assert rows[1].per_k is None  # a count 19 days old is not that day's
    assert rows[2].per_k is None  # no counts at all
    merged = ps.merge_cross_posts(rows)
    assert next(m for m in merged if m.sched == 7).per_k == 4.0  # only the platform that had a count
    assert ps.totals(rows)["per_k"] == 4.0


def test_the_hashtag_filter_matches_the_tag_not_the_bare_word():
    tagged, bare = row(1, words="win #Labor", tags=("#labor",)), row(2, words="labor win")
    f = ps.parse_filters({"tag": "#LABOR"})
    assert f.tag == "labor" and ps.narrow([tagged, bare], f) == [tagged]
    assert ps.tag_options([tagged, bare]) == [("labor", 1)]
