"""Sample data for the dashboard tests (and for looking at the pages): a small channel and two platforms."""
import math
from datetime import date, datetime, timedelta

from cypher_metrics.db import connect

LAST_DAY = date(2026, 10, 30)
NOW = datetime(2026, 10, 31, 3, 0)


def seed(settings, days: int = 400) -> dict:
    conn = connect(settings=settings)
    cur = conn.cursor()

    def one(sql, *args):
        cur.execute(sql, args)
        return cur.lastrowid

    cur.execute("SELECT id FROM source WHERE name='youtube'")
    yt_source = cur.fetchone()[0]
    yt = one("INSERT INTO account (source_id, external_id, handle) VALUES (%s, 'UC1', 'Cypher Report')", yt_source)
    one("INSERT INTO account_snapshot (account_id, taken_at, reading_date, followers, posts_count) VALUES (%s, %s, %s, 499, 3)",
        yt, NOW, NOW.date())
    videos = {}
    for key, title, kind, published, scale in (
        ("vShort1", "Union strike folk song <b>live</b>", "short", datetime(2025, 9, 1), 40),
        ("vLong1", "Why the rail strike matters", "video", datetime(2025, 3, 10), 12),
        ("vShort2", "Picket line in 30 seconds", "short", datetime(2026, 8, 2), 25),
    ):
        item = one("INSERT INTO content_item (account_id, kind, external_id, title, url, published_at, duration_seconds) "
                   "VALUES (%s, %s, %s, %s, NULL, %s, %s)", yt, kind, key, title, published, 45 if kind == "short" else 545)
        videos[key] = item
        total = 0
        for n in range(days):
            d = LAST_DAY - timedelta(days=n)
            if d < published.date():
                break
            views = int(scale * (1.2 + math.sin(n / 9)) * (1 + (n % 7 == 0)))
            if views == 0 or n % 11 == 5:
                continue  # Google leaves quiet days out
            total += views
            sid = one("INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, basis, source_ref, views, likes, comments, shares) "
                      "VALUES (%s, %s, %s, 'daily', NULL, %s, %s, %s, 0)", item, NOW, d, views, views // 10, views // 40)
            one("INSERT INTO youtube_item_snapshot (item_snapshot_id, watch_time_minutes, average_view_duration, average_view_percentage, "
                "subscribers_gained, subscribers_lost) VALUES (%s, %s, 30, 80, %s, %s)", sid, views * 0.6, views // 25, (views // 60))
        cum = one("INSERT INTO item_snapshot (content_item_id, taken_at, reading_date, basis, source_ref, views, likes, comments) "
                  "VALUES (%s, %s, NULL, 'cumulative', %s, %s, %s, %s)", item, NOW, f"youtube:stats:{key}:{NOW.date()}", total, total // 10, total // 40)
        if key == "vShort1":
            for t, v in (("SHORTS", 5000), ("YT_SEARCH", 1200), ("EXT_URL", 300), ("SUBSCRIBER", 150)):
                one("INSERT INTO traffic_snapshot (item_snapshot_id, source_type, referrer, views, watch_time_minutes) VALUES (%s, %s, '', %s, %s)",
                    cum, t, v, v * 0.5)
            for site, v in (("facebook.com", 200), ("bsky.app", 80), ("<script>x</script>.example", 20)):
                one("INSERT INTO traffic_snapshot (item_snapshot_id, source_type, referrer, views, watch_time_minutes) VALUES (%s, 'EXT_URL', %s, %s, 1)",
                    cum, site, v)
            for term, v in (("union strike song", 300), ("folk protest", 90)):
                one("INSERT INTO search_term_snapshot (item_snapshot_id, term, views) VALUES (%s, %s, %s)", cum, term, v)
            for i in range(1, 101):
                one("INSERT INTO youtube_retention_point (item_snapshot_id, elapsed_ratio, audience_watch_ratio, relative_retention_performance) "
                    "VALUES (%s, %s, %s, 0.5)", cum, i / 100, 1.3 - i / 120)

    accounts = {}
    texts = (
        "Workers win again at the plant! Proud of this union #labor #strike",
        "Grief and anger as the mill closes. A terrible loss for the town #labor",
        "New quote: solidarity is hope in action #quotes",
        "Read the full story on the rail strike vote",
        "Fear of layoffs grows as talks stall",
        "A joyful picket line today, music and food #strike",
    )
    kinds = (("custom_text", "custom_text", "Text post", 0), ("news_link", "news_link", "News link", 0),
             ("quote_image", "quote_image", "Quote card", 1), ("custom_text", "text_photo", "Text + photo", 2),
             ("custom_text", "thread", "Thread", 0))
    for pi, (platform, base) in enumerate((("bluesky", 820), ("mastodon", 310), ("facebook", 1500), ("threads", 240))):
        cur.execute("SELECT id FROM source WHERE name=%s", (platform,))
        source = cur.fetchone()[0]
        acct = one("INSERT INTO account (source_id, external_id) VALUES (%s, %s)", source, f"posting:{platform}")
        accounts[platform] = acct
        for n in range(60):
            d = LAST_DAY - timedelta(days=n)
            one("INSERT INTO account_snapshot (account_id, taken_at, reading_date, followers) VALUES (%s, %s, %s, %s)",
                acct, datetime.combine(d, datetime.min.time()), d, base - n * 2)
        for n in range(12):
            posted = NOW - timedelta(days=n * 3, hours=4 + (n % 4) * 3)
            ct, kk, kl, imgs = kinds[(n + pi) % len(kinds)]
            item = one("INSERT INTO content_item (account_id, kind, external_id, url, published_at, post_ref, availability, origin) "
                       "VALUES (%s, %s, %s, %s, %s, %s, 'public', 'system')", acct, "thread" if kk == "thread" else "post",
                       f"{platform}-{n}", f"https://{platform}.example/p/{n}", posted, str(1000 + n + 100 * pi))
            one("INSERT INTO posting_item (content_item_id, content_type, kind_key, kind_label, topic, author_field, image_count, scheduled_post_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", item, ct, kk, kl, "Labor" if platform == "threads" else None,
                "Labor" if ct == "quote_image" else None, imgs, 500 + n)
            body = f"Post {n} on {platform}: {texts[(n + pi) % len(texts)]} <i>again</i>"
            one("INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) VALUES (%s, 'sent', %s, %s, %s)",
                item, body, f"{platform}{n:060d}"[:64], NOW)
            for cp in (1, 7):
                one("INSERT INTO item_snapshot (content_item_id, taken_at, basis, checkpoint, source_ref, likes, comments, reposts, reach) "
                    "VALUES (%s, %s, 'cumulative', %s, %s, %s, %s, %s, %s)", item, posted + timedelta(days=cp), cp,
                    f"posting:engagement:{platform}{n}-{cp}", (n % 5) * cp + 1 + pi, n % 3, (n % 4) * cp,
                    (n + 1) * 40 * cp if platform == "facebook" else None)
    cur.execute("SELECT id FROM source WHERE name='youtube'")
    one("INSERT INTO pull_cursor (source_id, stream, after_id, updated_at) VALUES (%s, 'complete', 0, %s)", yt_source, NOW)
    one("INSERT INTO reading_run (source_id, batch_key, started_at, finished_at, status) VALUES (%s, 'daily:x', %s, %s, 'ok')",
        yt_source, NOW, NOW + timedelta(seconds=412))
    one("INSERT INTO reading_run (source_id, batch_key, started_at, finished_at, status, error) VALUES (%s, 'detail:x', %s, %s, 'failed', %s)",
        yt_source, NOW, NOW + timedelta(seconds=20), "HTTP 500 internalError: <b>boom</b>")
    conn.close()
    return {"youtube": yt, "videos": videos, "accounts": accounts}
