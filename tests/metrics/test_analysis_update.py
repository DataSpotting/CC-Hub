"""Retention overall, length, titles, one post across platforms, timing, hashtags, emotions, and the by-unit charts."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text as sql

from hub.metrics.insights import emotions, text
from hub.metrics.insights import posts as ps
from hub.metrics.insights import youtube as yti
from hub.metrics.web import queries as q
from tests.metrics.test_insights import row
from tests.metrics.test_web import login, site  # noqa: F401  (site is a fixture)

TZ = ZoneInfo("America/Chicago")
TODAY = date(2026, 11, 1)


# ---- chart units ----------------------------------------------------------------------------


def test_a_period_can_be_added_up_by_day_week_month_quarter_or_year():
    w = q.Window("all", date(2025, 11, 20), date(2026, 11, 1))
    counts = {u: len(q.buckets(w, u)[1]) for u in q.UNITS}
    assert counts == {"day": 347, "week": 50, "month": 13, "quarter": 5, "year": 2}
    assert q.buckets(w)[0] == "week"  # auto: under two years is weekly
    for unit in q.UNITS:  # every day is in exactly one bucket
        spans = q.buckets(w, unit)[1]
        assert spans[0][0] == w.start and spans[-1][1] == w.end
        assert all(b[0] == a[1] + timedelta(days=1) for a, b in zip(spans, spans[1:], strict=False))
    labels, short = q.bucket_labels(*q.buckets(w, "quarter"))
    assert labels[0] == "Q4 2025 (part)" and labels[1] == "Q1 2026" and labels[-1] == "Q4 2026 (part)" and short[1] == "Q1 2026"
    assert q.bucket_labels(*q.buckets(w, "year"))[0] == ["2025 (part)", "2026 (part)"]
    daily = {date(2026, 1, 1): {"v": 2}, date(2026, 3, 31): {"v": 3}, date(2026, 4, 1): {"v": 10}}
    assert q.bucketed(daily, q.buckets(w, "quarter")[1], "v") == [0, 5, 10, 0, 0]


def test_a_follower_count_is_the_last_reading_in_a_bucket_never_a_sum():
    spans = [(date(2026, 1, 1), date(2026, 1, 7)), (date(2026, 1, 8), date(2026, 1, 14)), (date(2026, 1, 15), date(2026, 1, 21))]
    points = [(date(2026, 1, 3), 100), (date(2026, 1, 7), 110), (date(2026, 1, 9), 120)]
    assert q.bucket_last(points, spans) == [110.0, 120.0, 120.0]  # a quiet week carries the count on
    assert q.bucket_last([(date(2026, 1, 10), 5)], spans) == [None, 5.0, 5.0]


# ---- emotions, hashtags -----------------------------------------------------------------------


def test_the_channels_own_subject_words_are_not_read_as_feelings():
    assert emotions.dominant(emotions.read(text.clean("Read the full story on the rail strike vote https://x.com/a"))) == emotions.NEUTRAL
    assert emotions.dominant(emotions.read("Police arrested striking workers at the rail yard")) == emotions.NEUTRAL
    assert emotions.dominant(emotions.read("A joyful picket line today, music and food #strike")) == "joy"
    assert emotions.dominant(emotions.read("Grief and anger as the mill closes. A terrible loss")) == "sadness"


def test_threads_posts_have_no_hashtag_feature_and_are_not_ranked_on_hashtags():
    kw = dict(format_label="Text post", author_field=None, image_count=0, hour=9, weekday=0)
    assert "hashtags" in text.features_of(text="Union win #labor", **kw).values
    assert "hashtags" not in text.features_of(text="Union win #labor", uses_hashtags=False, **kw).values
    rows = [row(1, "threads", words="Union win #labor"), row(2, "bluesky", words="Union win #labor")]
    ps.add_features(rows)
    assert "hashtags" not in rows[0].features.values and "hashtags" in rows[1].features.values


async def test_threads_hashtags_are_not_loaded_and_the_other_platforms_are(site):  # noqa: F811
    _, _, engine, _ = site
    async with engine.connect() as conn:
        rows = await ps.load_posts(conn, datetime(2026, 1, 1), datetime(2027, 1, 1), TZ)
    assert {r.platform for r in rows} == {"bluesky", "mastodon", "facebook", "threads"}
    assert all(r.tags == () for r in rows if r.platform == "threads")
    assert any(r.tags for r in rows if r.platform != "threads")
    board = ps.leaderboards(rows)
    assert all("threads" not in x["platforms"] for x in board["hashtags"]["ranked"] + board["hashtags"]["thin"])


# ---- one post, many platforms -----------------------------------------------------------------


def test_a_post_sent_to_five_platforms_is_one_post_with_the_average_of_its_scores():
    def r(id, platform, likes, sched, **kw):
        return row(id, platform, likes=likes, sched=sched, words=f"Same words {platform}", **kw)

    rows = [r(1, "bluesky", 2, 7, score=0.5), r(2, "threads", 4, 7, score=1.0), r(3, "facebook", 200, 7, score=2.0),
            r(4, "bluesky", 4, None, score=1.0), r(5, "bluesky", 6, 8, score=1.5), r(6, "facebook", 100, 8, score=1.0)]
    ps.add_features(rows)
    merged = ps.merge_cross_posts(rows)
    assert len(merged) == 3  # two cross-posts and one post made outside the app
    first = next(m for m in merged if m.sched == 7)
    assert first.platforms == ("bluesky", "facebook", "threads") and first.interactions == 206
    assert first.platform != "threads" and first.text != "Same words threads"  # not Threads' own text when there is another
    assert first.score == sum(r.score for r in rows[:3]) / 3
    assert next(m for m in merged if m.sched is None).platforms == ("bluesky",)
    assert ps.totals(merged)["posts"] == 3 and ps.totals(rows)["posts"] == 6


async def test_the_posts_page_counts_a_cross_post_once_unless_a_platform_is_chosen(site):  # noqa: F811
    client, _, engine, _ = site
    async with engine.connect() as conn:
        raw = await ps.scored_posts(conn, datetime(2026, 1, 1), datetime(2027, 1, 1), TZ)
    assert len(raw) == 48 and len(ps.merge_cross_posts(raw)) == 12
    await login(client)
    allp = (await client.get("/posts?period=all")).text
    one = (await client.get("/posts?period=all&platform=bluesky")).text
    assert '<div class="label">Posts</div><div class="value">12</div>' in allp
    assert "counts once here" in allp and "counts once here" not in one


# ---- when to post -----------------------------------------------------------------------------


async def test_timing_uses_each_posts_day_7_reading_one_row_per_post_and_says_what_it_left_out(site):  # noqa: F811
    _, _, engine, _ = site
    until = datetime(2027, 1, 1)
    # The seed: 12 posts a platform, three days apart, read at 1 and 7 days. A post needs five
    # earlier posts at the same checkpoint to have a usual, so the first five are left out.
    async with engine.connect() as conn:
        rows, raw, left_out = await ps.load_timing(conn, until, TZ, None)
        assert len(rows) == 7 and len(raw) == 28 and left_out == 20
        assert all(len(r.platforms) == 4 for r in rows)
        assert all(r.checkpoint == 7 and r.early is not None and r.score is not None for r in rows)
        one_platform, _, _ = await ps.load_timing(conn, until, TZ, None, "bluesky")
        assert len(one_platform) == 7 and all(r.platforms == ("bluesky",) for r in one_platform)
    async with engine.begin() as conn:  # a post whose day-7 reading is not in yet is left out, and said so
        await conn.execute(sql("DELETE s FROM item_snapshot s JOIN content_item c ON c.id = s.content_item_id "
                               "WHERE c.external_id = 'bluesky-0' AND s.checkpoint = 7"))
    async with engine.connect() as conn:
        rows, raw, left_out = await ps.load_timing(conn, until, TZ, None)
        assert left_out == 21 and len(rows) == 7  # the other platforms' copies still carry that post
        recent, _, _ = await ps.load_timing(conn, datetime(2026, 10, 20), TZ, 30)
        assert all(r.local.date() >= date(2026, 9, 20) for r in recent)  # only the last 30 days before `until`


def test_a_slot_needs_ten_scored_posts_and_days_and_bands_say_the_same_with_more_behind_them():
    rows = [row(i, hour=9, score=3.0) for i in range(10)] + [row(20 + i, hour=14, score=1.0) for i in range(3)] + [row(30, hour=20, score=0.5)]
    t = ps.best_times(rows)
    assert [(c["weekday"], c["hour"]) for c in t["top"]] == [(1, 9)]
    assert next(d for d in t["days"] if d["label"] == "Tuesday")["posts"] == 14
    assert next(b for b in t["bands"] if b["label"] == "morning")["best"]  # 9 am is morning
    assert t["first"] == t["last"] == date(2026, 10, 20)


# ---- the pages --------------------------------------------------------------------------------


async def test_the_posts_page_has_no_post_list_puts_followers_first_and_adds_up_by_the_chosen_unit(site):  # noqa: F811
    client, *_ = site
    await login(client)
    page = (await client.get("/posts?period=90")).text
    assert 'id="list"' not in page and "The posts" not in page  # the operator reads posts in the database
    assert page.index("Followers, all platforms") < page.index("by the day posts went out")
    quarterly = (await client.get("/posts?period=all&by=quarter")).text
    assert "per quarter" in quarterly
    assert "per month" in (await client.get("/?period=all&by=month")).text
    assert "per year" in (await client.get("/videos/vShort1?by=year")).text
    assert "per week" in (await client.get("/?period=365&by=bogus")).text  # an unknown unit is ignored: auto
    overview = (await client.get("/?period=28")).text
    assert 'aria-label="bluesky interactions trend"' in overview and 'aria-label="bluesky followers trend"' in overview


async def test_retention_and_titles_pages_render_and_keep_the_kinds_apart(site):  # noqa: F811
    client, *_ = site
    await login(client)
    page = (await client.get("/retention")).text
    assert "Audience retention, overall" in page and "1 of 2 have a retention curve" in page
    assert "<h2>Shorts</h2>" in page and "<h2>Live streams</h2>" not in page  # only the Shorts have a curve in the sample
    assert "Not enough videos yet" in page  # the small sample channel has fewer than 10 of any kind
    titles = (await client.get("/titles?period=365")).text
    assert "Not enough videos here yet" in titles and "How to read this" in titles
    assert 'href="/titles?kind=video&amp;period=365" aria-current="true"' in titles or 'kind=video&period=365" aria-current' in titles
    assert "Not enough shorts here yet" in (await client.get("/titles?kind=short")).text
    assert (await client.get("/retention?period=7")).status_code == 200 and (await client.get("/titles?period=bogus")).status_code == 200


def vid(i, kind="short", **over):
    base = dict(id=i, key=f"v{i}", title=f"Title {i}", kind=kind, published=datetime(2026, 1, 1), duration=30, views=1000,
                likes=50, comments=5, shares=3, subs=4, avp=70.0, views_28=800, minutes=100.0)
    return {**base, **over}


def test_retention_is_one_curve_per_kind_by_share_of_the_video_and_weighted_or_median():
    videos = [vid(1, views=900), vid(2, views=100), vid(3, "video", views=50)]
    curves = {1: [(0.5, 0.8), (1.0, 0.4)], 2: [(0.5, 0.2), (1.0, 0.1)], 3: [(0.5, 0.9), (1.0, 0.6)]}
    out = yti.aggregate_retention(curves, videos)
    assert set(out) == {"short", "video"}  # kinds never mixed; no live streams, none shown
    half = next(p for p in out["short"]["points"] if p["ratio"] == 0.5)
    assert round(half["audience"], 1) == 74.0  # (0.8 * 900 + 0.2 * 100) / 1000
    assert round(half["typical"], 1) == 50.0 and half["videos"] == 2
    assert next(p for p in out["video"]["points"] if p["ratio"] == 0.5)["audience"] == 90.0


def test_length_goes_with_results_per_kind_with_an_honest_word_for_the_link():
    shorts = [vid(i, duration=10 + i * 3, avp=95 - i * 3, views_28=2000 - i * 100) for i in range(12)]
    other = [vid(100 + i, "video", duration=600) for i in range(3)]
    out = yti.length_effects(shorts + other, "short", TODAY)
    assert out["videos"] == 12 and out["links"]["avp"]["words"] == "a strong link: longer is lower"
    assert sum(r["videos"] for r in out["rows"]) == 12 and out["rows"][0]["label"] == "under 15 s"
    assert yti.length_effects(shorts + other, "video", TODAY) is None  # three videos say nothing
    assert yti.spearman([1, 2, 3], [1, 2, 3]) is None  # nor does a correlation of three
    assert yti.length_band("video", 200) == "3–5 min" and yti.length_band("live", 4000) == "1–2 hours"


def test_a_video_under_the_view_floor_has_no_rate_and_a_young_one_has_no_28_day_figure():
    assert yti.metric_values(vid(1, views=50), TODAY)["likes"] is None
    assert yti.metric_values(vid(1, published=datetime(2026, 10, 25)), TODAY)["views_28"] is None
    assert yti.metric_values(vid(1), TODAY)["likes"] == 50.0


def test_title_wording_is_compared_with_the_usual_video_of_its_own_kind():
    asked = [vid(i, title=f"Why the strike matters {i}?", views_28=2000) for i in range(6)]
    plain = [vid(10 + i, title=f"Strike update number {i}", views_28=1000) for i in range(6)]
    long_ones = [vid(50 + i, "video", title="Something else", views_28=5) for i in range(12)]
    out = yti.analyse_titles(asked + plain + long_ones, "short", TODAY)
    question = next(f for f in out["features"] if f["key"] == "question")
    lifts = {r["label"]: r["lifts"]["views_28"] for r in question["rows"]}
    assert lifts["a question"] > 1.15 and lifts["not a question"] < 0.87
    assert out["videos"] == 12  # the other kind's titles are not in it
    assert "matters" in [w["word"] for w in out["best_words"]]
    assert yti.analyse_titles(asked[:4], "short", TODAY) is None
    f = yti.title_features("WOW: 5 Ways You Lost!")
    assert f["caps"] == "has an ALL-CAPS word" and f["number"] == "has a number" and f["you"] == "speaks to “you”"
    assert f["separator"] == "has a colon, dash or pipe" and f["exclaim"] == "has an exclamation mark"


async def test_followers_are_one_line_the_platforms_added_together_or_the_one_chosen(site):  # noqa: F811
    client, *_ = site
    await login(client)
    allp = (await client.get("/posts?period=28")).text
    assert allp.count("Followers, all platforms") >= 1 and "Bluesky followers" not in allp
    one = (await client.get("/posts?period=28&platform=bluesky")).text
    assert "Bluesky followers" in one and "Followers, all platforms" not in one
    # the seed: bluesky 820, mastodon 310, facebook 1500, threads 240 on the last day
    assert "2,870" in allp  # the tile and the line's end label are the same sum
    assert [k for k in ps.TIMING] == ["7", "28", "90", "365", "all"] and ps.DEFAULT_TIMING == "90"


def test_a_slot_is_its_median_post_so_one_viral_post_cannot_make_it_best():
    rows = [row(1, hour=9, score=500.0)] + [row(i, hour=9, score=0.1) for i in range(2, 11)] \
        + [row(20 + i, hour=14, score=1.0) for i in range(10)]
    t = ps.best_times(rows)
    assert [(c["weekday"], c["hour"]) for c in t["top"]][0] == (1, 14)


async def test_timing_compares_each_post_with_its_platform_at_the_same_checkpoint(site):  # noqa: F811
    _, _, engine, _ = site
    async with engine.begin() as conn:
        # An old post the history load read once, at 30 days, with a big 30-day number.
        await conn.execute(sql("UPDATE item_snapshot s JOIN content_item c ON c.id = s.content_item_id "
                               "SET s.checkpoint = 30, s.likes = s.likes * 10 WHERE c.external_id = 'bluesky-11' AND s.checkpoint = 7"))
    async with engine.connect() as conn:
        rows, _, _ = await ps.load_timing(conn, datetime(2027, 1, 1), TZ, None, "bluesky")
    # Its only 30-day reading has no other 30-day readings before it: no usual, so it is not judged
    # rather than set against day-7 numbers.
    assert all(r.permalink != "https://bluesky.example/p/11" for r in rows)
    assert all(r.checkpoint == 7 for r in rows)


async def test_all_time_on_the_posts_page_starts_at_the_first_post_and_the_follower_gap_is_said(site):  # noqa: F811
    client, *_ = site
    await login(client)
    page = (await client.get("/posts?period=all")).text
    assert "Known gap:" in page and "follower counts start" in page
    first = min(datetime(2026, 10, 31, 3) - timedelta(days=n * 3, hours=4 + (n % 4) * 3) for n in range(12))
    assert ps.to_local(first, TZ).strftime("%b") in page  # the window opens on the first post's day, not ten years back
    assert "Known gap" in (await client.get("/?period=28")).text


async def test_the_follower_chart_shows_change_by_default_and_the_total_on_request(site):  # noqa: F811
    client, *_ = site
    await login(client)
    change = (await client.get("/posts?period=28&by=week")).text
    assert "Followers, all platforms, gained per week" in change and "Net new followers" in change
    total = (await client.get("/posts?period=28&followers=total")).text
    assert "Followers, all platforms</h2>" in total and "gained per" not in total


def test_a_chart_with_a_loss_draws_below_zero():
    from hub.metrics.web.charts import LineChart, Series

    c = LineChart("t", ["a", "b", "c"], [Series("x", 1, [5, -3, 12])])
    assert c.ticks[0] < 0 < c.ticks[-1] and 0 in c.ticks
    assert c.y(-3) > c.y(0) > c.y(12)


async def test_a_videos_page_says_where_and_when_the_social_accounts_shared_it(site):  # noqa: F811
    client, _, engine, _ = site
    async with engine.begin() as conn:
        item, posted = (await conn.execute(sql(
            "SELECT c.id, c.published_at FROM content_item c JOIN account a ON a.id = c.account_id "
            "WHERE a.external_id = 'posting:bluesky' ORDER BY c.published_at DESC LIMIT 1"))).first()
        await conn.execute(sql("INSERT INTO posting_video_link (content_item_id, video_id) VALUES (:i, 'vShort1')"), {"i": item})
        first_day = (await conn.execute(sql(
            "SELECT MIN(s.reading_date) FROM item_snapshot s JOIN content_item c ON c.id = s.content_item_id "
            "WHERE c.external_id = 'vShort1' AND s.basis = 'daily'"))).scalar()
    await login(client)
    page = (await client.get("/videos/vShort1")).text
    assert "Shared on the social accounts" in page and 'href="https://bluesky.example/p/0"' in page
    assert "Shared on Bluesky" in page  # the chart's mark and its tooltip note
    assert "so far" in page  # shared on the last day Google reported: the days after are not in yet
    assert first_day is not None and "Shared on the social accounts" not in (await client.get("/videos/vLong1")).text
    # Views around a share: the three days before, and that day and the two after; minutes are not views.
    assert q.around({date(2026, 10, 1): {"short": 5, "minutes": 9}, date(2026, 10, 3): {"video": 2}}, date(2026, 10, 3)) == (5, 2)
