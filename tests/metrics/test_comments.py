"""Comments: pulled from the posting app's export and from YouTube, and the Comments page."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from hub.metrics.insights import comments as cm
from tests.metrics.dashboard_seed import NOW as SEED_NOW
from tests.metrics.test_puller import FakePosting, post, rows
from tests.metrics.test_puller import run as run_posting
from tests.metrics.test_web import login, site  # noqa: F401 (the fixture)
from tests.metrics.test_youtube_puller import FakeGoogle, video
from tests.metrics.test_youtube_puller import run as run_youtube


def comment(id, post_id, platform="bluesky", **over):
    base = {"id": id, "published_post_id": post_id, "platform": platform, "external_id": f"c{id}", "parent_external_id": None,
            "author_handle": "ann", "author_name": "Ann", "text": f"comment {id}", "posted_at": "2026-10-21T10:00:00+00:00",
            "likes": 1, "own": False, "fetched_at": "2026-10-27T10:00:00+00:00"}
    return {**base, **over}


SQL = ("SELECT c.external_id, m.external_id, m.parent_external_id, m.author_handle, m.body, m.likes, m.is_owner "
       "FROM content_comment m JOIN content_item c ON c.id = m.content_item_id ORDER BY m.external_id")


async def test_the_posting_app_s_comments_land_under_their_posts_and_a_re_read_updates_them(migrated):
    fake = FakePosting()
    fake.posts = [post(1)]
    fake.comments = [comment(1, 1, text="Where?"), comment(2, 1, author_handle="me", own=True, parent_external_id="c1",
                                                           text="Thursday.", likes=None)]
    report = await run_posting(migrated, fake)
    assert report.ok and report.comments == 2
    assert await rows(migrated, SQL) == [("ext1", "c1", None, "ann", "Where?", 1, 0), ("ext1", "c2", "c1", "me", "Thursday.", None, 1)]
    fake.comments[0] = comment(1, 1, text="Where? (edited)", likes=4, fetched_at="2026-10-28T09:00:00+00:00")
    await run_posting(migrated, fake)
    got = await rows(migrated, SQL)
    assert len(got) == 2 and got[0][4:6] == ("Where? (edited)", 4)


async def test_a_comment_ahead_of_its_post_waits_and_an_older_posting_app_is_no_failure(migrated):
    fake = FakePosting()
    fake.posts = [post(1)]
    fake.comments = [comment(1, 1), comment(2, 99)]
    report = await run_posting(migrated, fake)
    assert "post 99, which has not been pulled" in report.stopped["comments"]
    assert [r[1] for r in await rows(migrated, SQL)] == ["c1"]

    old = FakePosting()
    old.posts = [post(1)]
    handle = old.handle
    old.handle = lambda request: (__import__("httpx").Response(404, json={"detail": "Not Found"})
                                  if request.url.path.endswith("/comments") else handle(request))
    report = await run_posting(migrated, old)
    assert report.ok, report.stopped


def thread(video_id, comment_id, when, text, author="UCfan", name="@fan", replies=()):
    def snippet(cid, w, t, a, n, **more):
        return {"id": cid, "snippet": {"videoId": video_id, "textOriginal": t, "authorDisplayName": n,
                                      "authorChannelId": {"value": a}, "likeCount": 2, "publishedAt": w, **more}}
    return {"id": comment_id, "snippet": {"videoId": video_id, "topLevelComment": snippet(comment_id, when, text, author, name),
                                          "totalReplyCount": len(replies)},
            "replies": {"comments": [snippet(rid, rw, rt, ra, rn, parentId=comment_id) for rid, rw, rt, ra, rn in replies]}}


async def test_youtube_comments_are_read_newest_first_and_the_channel_s_own_are_marked(migrated):
    fake = FakeGoogle([video("v1"), video("v2")])
    fake.comment_threads = [
        thread("v1", "t1", "2026-10-29T10:00:00Z", "Is part two coming?",
               replies=[("t1.r1", "2026-10-29T11:00:00Z", "Next week!", "UC1", "@CypherReport")]),
        thread("vPrivate", "t2", "2026-10-28T10:00:00Z", "On a video not listed"),
        thread("v2", "t3", "2026-10-20T10:00:00Z", "Great"),
        thread("v2", "t4", "2024-01-01T10:00:00Z", "Too old for the first read"),
    ]
    report = await run_youtube(migrated, fake)
    assert report.ok and "comments" not in report.skipped and report.comments == 3
    got = await rows(migrated, SQL)
    assert [(g[0], g[1], g[2], g[6]) for g in got] == [("v1", "t1", None, 0), ("v1", "t1.r1", "t1", 1), ("v2", "t3", None, 0)]
    assert got[0][3:6] == ("@fan", "Is part two coming?", 2)

    # The next run asks only for what is newer (a couple of days of overlap), and re-stores nothing twice.
    fake.comment_threads.insert(0, thread("v2", "t5", "2026-10-30T09:00:00Z", "New one"))
    report = await run_youtube(migrated, fake, now=datetime(2026, 10, 31, 10, 0))
    assert report.comments == 3  # t5, t1 and its reply: t3 is older than the overlap
    assert len(await rows(migrated, SQL)) == 4


async def test_a_refused_comment_read_does_not_stop_the_youtube_pull(migrated):
    fake = FakeGoogle([video("v1")])
    fake.comments_refused = True
    report = await run_youtube(migrated, fake)
    assert report.ok and "Insufficient Permission" in report.skipped["comments"]


def rowd(item, ext, body, *, own=False, parent=None, author="ann", where="youtube", when=datetime(2026, 10, 20)):
    return {"item_id": item, "external_id": ext, "parent": parent, "author": author, "body": body, "published_at": when,
            "likes": 0, "own": own, "where": where, "title": f"Video {item}", "url": None, "link": f"/videos/v{item}"}


def test_questions_are_found_and_marked_answered_by_your_own_reply():
    rows_ = [rowd(1, "a", "How do I join the union"), rowd(1, "b", "Great video"), rowd(1, "c", "Source for this?"),
             rowd(1, "d", "Here it is", own=True, parent="c"), rowd(2, "e", "What about rent?", author="bo")]
    asked = cm.questions(rows_)
    assert [(q["external_id"], q["answered"]) for q in asked] == [("a", False), ("e", False), ("c", True)]
    assert cm.is_question("why now") and not cm.is_question("Great work, thank you")


def test_tone_words_talk_and_regulars_count_others_only():
    rows_ = [rowd(1, "a", "I love this, wonderful work"), rowd(1, "b", "This is terrible and wrong", author="bo"),
             rowd(2, "c", "rent rent prices", author="bo"), rowd(2, "d", "thank you all", own=True)]
    mood = cm.tone(rows_)
    assert mood["total"] == 3 and mood["counts"]["positive"] == 1 and mood["counts"]["negative"] == 1
    assert ("rent", 1) in cm.common_words(rows_)  # once per comment
    talked = cm.talked_about(rows_)
    assert [(t["item_id"], t["comments"], t["people"]) for t in talked] == [(1, 2, 2), (2, 1, 1)]
    assert [(r["author"], r["comments"], r["items"]) for r in cm.regulars(rows_)] == [("bo", 2, 2), ("ann", 1, 1)]


async def test_the_comments_page_shows_questions_escaped(site):  # noqa: F811
    client, s, engine, _ = site
    await login(client)
    assert "No comments in this view yet" in (await client.get("/comments")).text
    async with engine.begin() as conn:
        item = (await conn.execute(text("SELECT id FROM content_item WHERE external_id = 'vShort1'"))).scalar()
        for ext, body, own, parent in (("q1", "Is this <b>true</b>?", 0, None), ("r1", "Yes", 1, "q1"), ("x1", "Nice one", 0, None)):
            await conn.execute(text(
                "INSERT INTO content_comment (content_item_id, external_id, parent_external_id, author_handle, body, published_at, "
                "is_owner, fetched_at) VALUES (:i, :e, :p, 'fan', :b, :at, :o, :at)"),
                {"i": item, "e": ext, "p": parent, "b": body, "o": own, "at": SEED_NOW - timedelta(hours=2)})
    page = (await client.get("/comments?period=7")).text
    assert "Is this &lt;b&gt;true&lt;/b&gt;?" in page and "<b>true</b>" not in page
    assert "2 comments from others" in page and "Most talked about" in page and ">yes<" in page
    assert (await client.get("/comments?where=youtube&period=all")).status_code == 200
    video = (await client.get("/videos/vShort1")).text
    assert "2 read here" in video


@pytest.mark.parametrize("path", ["/comments", "/comments?where=bluesky", "/comments?period=all", "/admin"])
async def test_the_comment_pages_render(site, path):  # noqa: F811
    client, *_ = site
    await login(client)
    r = await client.get(path)
    assert r.status_code == 200 and "Traceback" not in r.text
