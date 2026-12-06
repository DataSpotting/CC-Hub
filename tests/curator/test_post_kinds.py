"""Posts that are the operator's own take, threads, and Instagram with a photo."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from hub.curator import drafting, fulltext, posting, threads
from hub.curator.models import ArticleRating, PublishedPost
from tests.curator import test_posts_page
from tests.curator.conftest import make_article, make_source
from tests.curator.test_posts_page import LOCAL, _draft, form, fresh

#: The Posts page tests' fake droplet, as a fixture here too.
droplet = test_posts_page.droplet

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_a_line_of_dashes_splits_a_thread():
    text = "First thought.\n---\nSecond thought.\n  ----  \nThird."
    assert threads.parts_of(text) == ["First thought.", "Second thought.", "Third."]
    assert threads.plain(text) == "First thought.\n\nSecond thought.\n\nThird."
    assert threads.parts_of("No split -- just a dash.\n---") == []
    assert threads.with_marks(["One.", "Two."]) == "One.\n---\nTwo."


async def test_commentary_sends_no_link_and_needs_a_rating(web, session, droplet):
    post = await _draft(session, kind="commentary")
    post_id, article_id = post.id, post.article_id
    response = await web.post(f"/posts/{post_id}/approve",
                              data=form(kind="commentary", text="What this made me think."), headers=LOCAL)
    assert "Rate+the+story" in response.headers["location"] or "Rate%20the%20story" in response.headers["location"]
    assert (await fresh(session, post_id)).status == "draft"
    assert droplet.submitted == []

    response = await web.post(
        f"/posts/{post_id}/approve",
        data=form(kind="commentary", text="What this made me think.", interest="4", factuality="5",
                  feedback="Made me think about housing."),
        headers=LOCAL,
    )
    assert "Sending" in response.headers["location"]
    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    sent = droplet.submitted[0]
    assert sent["link"] is None and sent["text"] == "What this made me think."
    (rating,) = (await session.scalars(select(ArticleRating).where(ArticleRating.article_id == article_id))).all()
    assert (rating.interest, rating.factuality, rating.feedback_text) == (4, 5, "Made me think about housing.")
    assert (await fresh(session, post_id)).article_id == article_id, "still tied to its story"


async def test_an_article_post_needs_no_rating_and_keeps_its_link(web, session, droplet):
    post = await _draft(session)
    await web.post(f"/posts/{post.id}/approve", data=form(), headers=LOCAL)
    from hub.curator.web import app

    await posting.wait_for(app.state.send_tasks)
    assert droplet.submitted[0]["link"].startswith("http")


async def test_a_thread_goes_to_the_droplet_as_its_parts(session):
    post = await _draft(session, text="Opening.\n---\nMiddle.\n---\nClose.",
                        thread={"numbered": True, "link": "last"})
    await session.refresh(post, ["article"])
    payload = posting.payload_for(post)
    assert payload["thread"] == ["Opening.", "Middle.", "Close."]
    assert payload["text"] == "Opening.\n\nMiddle.\n\nClose."
    assert payload["thread_numbered"] is True and payload["thread_link"] == "last"
    assert "auto_thread" not in payload

    post.text, post.thread = "One long post.", {"auto": True, "link": "last"}
    post.kind = "summary"
    payload = posting.payload_for(post)
    assert payload["auto_thread"] is True and "thread" not in payload
    assert payload["link"] is None and "thread_link" not in payload, "no link, nowhere to put it"


async def test_the_form_saves_the_thread_settings(web, session, droplet):
    post = await _draft(session)
    await web.post(f"/posts/{post.id}/save",
                   data=form(thread_shown="1", thread_auto="on", thread_link="last"), headers=LOCAL)
    assert (await fresh(session, post.id)).thread == {"auto": True, "numbered": False, "link": "last"}
    await web.post(f"/posts/{post.id}/save", data=form(thread_shown="1"), headers=LOCAL)
    assert (await fresh(session, post.id)).thread is None


async def test_a_thread_edited_on_the_droplet_keeps_its_split(session):
    post = await _draft(session)
    posting._take_droplet_edit(post, {"text": "A\n\nB", "thread": ["A", "B"], "edited_at": "x"})
    assert post.text == "A\n---\nB"


async def test_write_my_own_and_summaries_can_be_made_alongside_the_article_post(
        web, session, monkeypatch, ollama_on):
    source = await make_source(session, "Reuters", source_type="publisher")
    article = await make_article(session, source, "Fed holds")
    article_id = article.id
    seen = []

    async def fake_write(ollama, article, credit, budget, examples, kind="article", **_):
        seen.append(kind)
        return drafting.DraftReply(headline="Fed holds", text="The Fed held, according to Reuters."), []

    async def fake_text(session, client, article, link=None, **_):
        return "The article's own text."

    monkeypatch.setattr(drafting, "write_draft", fake_write)
    monkeypatch.setattr(fulltext, "text_for", fake_text)
    for kind in ("article", "summary", "commentary", "commentary"):
        response = await web.post(f"/articles/{article_id}/draft", data={"kind": kind}, headers=LOCAL)
        assert response.status_code == 303
    posts = (await session.scalars(
        select(PublishedPost).where(PublishedPost.article_id == article_id).order_by(PublishedPost.id)
    )).unique().all()
    assert [p.kind for p in posts] == ["article", "summary", "commentary", "commentary"]
    assert seen == ["article", "summary"]
    assert posts[2].text == "" and posts[2].status == "draft"

    response = await web.post(f"/articles/{article_id}/draft", data={"kind": "article"}, headers=LOCAL)
    assert "already+has+a+post" in response.headers["location"]

    page = await web.get("/posts")
    assert "Just my commentary" in page.text and "Write my own" not in page.text
    assert (await web.get("/?days=0")).text.count("Write my own") >= 1


def test_summary_and_article_prompts_differ():
    from types import SimpleNamespace

    article = SimpleNamespace(title="T", summary="S", content=None)
    article_prompt = drafting.build_messages(article, "Reuters", 200, [])[0]["content"]
    summary_prompt = drafting.build_messages(article, "Reuters", 200, [], "summary")[0]["content"]
    assert "never as a list" in summary_prompt and "list" not in article_prompt
    assert "according to Reuters" in summary_prompt and "At most 200 characters" in summary_prompt


async def test_examples_come_from_the_same_kind_of_post(session):
    for kind, text in ((None, "Old article post."), ("summary", "A summary.\n---\nMy view.")):
        post = await _draft(session, text=text, kind=kind, title=f"Story {kind}")
        post.status = "posted"
        post.tone = "neutral" if kind else None
    await session.commit()
    assert await drafting.approved_examples(session) == ["Old article post."]
    assert await drafting.approved_examples(session, "summary") == ["A summary.\n\nMy view."]
    assert await drafting.approved_examples(session, "summary", "angry") == [], "only the same tone"


async def test_instagram_is_offered_once_there_is_a_photo_and_needs_one(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    assert 'value="instagram"' not in (await web.get("/posts")).text
    files = {"images": ("p.png", PNG, "image/png")}
    await web.post(f"/posts/{post_id}/save", data=form(), files=files, headers=LOCAL)
    assert 'value="instagram"' in (await web.get("/posts")).text

    post = await fresh(session, post_id)
    post.images = []
    await session.commit()
    response = await web.post(f"/posts/{post_id}/approve",
                              data=form(platforms=["bluesky", "instagram"]), headers=LOCAL)
    assert "Instagram+only+takes" in response.headers["location"]


def test_counters_know_where_a_thread_is_possible():
    rules = {
        "bluesky": drafting.PlatformRule("bluesky", 300, "card", threads=True),
        "mastodon": drafting.PlatformRule("mastodon", 500, "post"),
    }
    from hub.curator.web import _counters

    counters = _counters(rules, ["bluesky", "mastodon"], None)
    assert counters["bluesky"]["threads"] and not counters["mastodon"]["threads"]
    assert counters["mastodon"]["link_cost"] == 0, "no link sent, nothing counted"
    assert _counters(rules, ["mastodon"], "https://x.test/a")["mastodon"]["link_cost"] == 25


async def test_a_thread_typed_in_a_browser_is_seen(web, session, droplet):
    """A browser sends a textarea's line breaks as \r\n; the split used to miss
    every "---" line because of the \r, so nothing ever became a thread."""
    post = await _draft(session)
    post_id = post.id
    await web.post(f"/posts/{post_id}/save", data=form(text="First post.\r\n---\r\nSecond post."),
                   headers=LOCAL)
    post = await fresh(session, post_id)
    assert post.text == "First post.\n---\nSecond post."
    await session.refresh(post, ["article"])
    assert posting.payload_for(post)["thread"] == ["First post.", "Second post."]
    page = (await web.get("/posts")).text
    assert "A thread of 2 posts" in page and "Second post." in page
    assert threads.parts_of("One.\n—\nTwo.") == ["One.", "Two."], "autocorrect's em dash"


# --- More links, markers and the droplet's warnings ---------------------------------

STATEMENT = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261005a.htm"


async def test_more_links_are_kept_sent_and_their_markers_checked(web, session, droplet):
    post = await _draft(session)
    post_id = post.id
    await web.post(f"/posts/{post_id}/save", headers=LOCAL, data=form(
        text="The Fed held [link 1]. The statement: [link 2]",
        extra_links=f"{STATEMENT}\n\n{STATEMENT}\n"))
    post = await fresh(session, post_id)
    assert post.extra_links == [STATEMENT]
    await session.refresh(post, ["article"])
    assert posting.payload_for(post)["links"] == [STATEMENT]

    bad = await web.post(f"/posts/{post_id}/save", headers=LOCAL,
                         data=form(extra_links="ftp://nope"))
    assert "error=" in bad.headers["location"]

    too_many = await web.post(f"/posts/{post_id}/approve", headers=LOCAL,
                              data=form(text="See [link 3]", extra_links=STATEMENT))
    assert "link+3" in too_many.headers["location"] or "link%203" in too_many.headers["location"]
    assert droplet.submitted == []


async def test_threads_first_post_link_is_refused_before_sending(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/approve", headers=LOCAL, data=form(
        text="Read it: [link]\n---\nWhat it means.", platforms=["bluesky", "threads"]))
    assert "Threads+can" in response.headers["location"]
    assert droplet.submitted == []
    # Without Threads the same thread goes.
    ok = await web.post(f"/posts/{post.id}/approve", headers=LOCAL, data=form(
        text="Read it: [link]\n---\nWhat it means.", platforms=["bluesky"]))
    assert "Sending" in ok.headers["location"]


async def test_a_check_shows_hashtags_the_droplet_will_leave_off(web, session):
    post = await _draft(session)
    post.results = {"check": {"bluesky": {"ok": True, "warnings": [
        "Bluesky: #Economy won't fit and will be left off."]}}}
    await session.commit()
    page = (await web.get("/posts")).text
    assert "#Economy won&#39;t fit and will be left off" in page or "#Economy won't fit" in page


# --- per-post settings in a thread -------------------------------------------------

TEXT = "@photo 2\n@tags #Economy, markets\nFirst thought.\n---\n@topic Sport\nSecond.\n---\nThird."


def test_directive_lines_set_things_for_one_post_and_are_not_sent():
    assert threads.parts_of(TEXT) == ["First thought.", "Second.", "Third."]
    assert threads.plain(TEXT) == "First thought.\n\nSecond.\n\nThird."
    assert threads.part_settings(TEXT) == [
        {"images": [1], "hashtags": ["Economy", "markets"]}, {"topic": "Sport"}, {},
    ]
    # No settings, no list; and a lone post never sends a directive as words.
    assert threads.part_settings("One.\n---\nTwo.") == []
    # A lone post is sent as typed; a line plainly meant as a directive is
    # asked about before sending, and one that is words is just sent.
    assert threads.plain("@topic Economy\nJust a post.") == "@topic Economy\nJust a post."
    assert threads.stray_directive("@topic Economy\nJust a post.") == "@topic Economy"
    assert any("only sets something" in p for p in threads.marker_problems("@photo 1\nA post.", 1, {}, 1))
    natural = "@Photos from the scene show the damage, according to AP."
    assert threads.plain(natural) == natural and threads.stray_directive(natural) is None
    assert threads.stray_directive("@tags are a thing now, according to AP.") is None


def test_directives_round_trip_through_the_draft_box():
    marked = threads.with_marks(["One.", "Two."], [{"images": [0, 2], "topic": "Sport"}, {"hashtags": ["a"]}])
    assert marked == "@photos 1,3\n@topic Sport\nOne.\n---\n@tags #a\nTwo."
    assert threads.part_settings(marked) == [{"images": [0, 2], "topic": "Sport"}, {"hashtags": ["a"]}]


def test_bad_directives_are_said_before_sending():
    text = "@photo 3\nOne.\n---\n@topic A & B\nTwo.\n---\n@photo x\nThree."
    problems = threads.marker_problems(text, 0, {}, photo_count=2)
    assert any("Post 1 asks for photo 3" in p for p in problems)
    assert any("Post 2" in p and "topic" in p for p in problems)
    assert any("Post 3" in p and "@photo" in p for p in problems)
    assert threads.marker_problems("@photo 2\nOne.\n---\nTwo.", 0, {}, photo_count=2) == []


async def test_per_post_settings_go_to_the_droplet_as_thread_meta(session):
    post = await _draft(session, text="@photo 2\nOpening.\n---\n@topic Sport\n@tags #a\nClose.")
    post.images = [{"file": "a.png"}, {"file": "b.png"}]
    await session.refresh(post, ["article"])
    payload = posting.payload_for(post)
    assert payload["thread"] == ["Opening.", "Close."]
    assert payload["thread_meta"] == [{"images": [1]}, {"hashtags": ["a"], "topic": "Sport"}]
    # A thread with nothing set sends no meta at all, as before.
    post.text = "Opening.\n---\nClose."
    assert "thread_meta" not in posting.payload_for(post)


async def test_a_thread_edited_on_the_droplet_keeps_each_posts_settings(session):
    post = await _draft(session)
    posting._take_droplet_edit(post, {
        "text": "A\n\nB", "thread": ["A", "B"], "edited_at": "x",
        "thread_meta": [{}, {"images": [0], "topic": "Sport"}],
    })
    assert post.text == "A\n---\n@photos 1\n@topic Sport\nB"


async def test_a_photo_the_post_does_not_have_is_refused_before_sending(session):
    post = await _draft(session, text="@photo 4\nOne.\n---\nTwo.")
    post.images = [{"file": "a.png"}]
    with pytest.raises(posting.EditRejected, match="photo 4"):
        await posting.check_ready_to_send(session, post)


async def test_every_kind_of_draft_offers_the_story_rating(web, session, droplet):
    # The operator's ask: the rating box is there whatever the post is, an
    # article post included, and even once the story has been rated.
    article_post = await _draft(session)
    summary = await _draft(session, kind="summary", title="Another story")
    session.add(ArticleRating(article_id=article_post.article_id, interest=4, factuality=4,
                              created_at=article_post.created_at))
    await session.commit()
    page = (await web.get("/posts")).text
    assert page.count('class="wide rating-inline"') == 2
    assert "You rated it interest 4/5" in page

    await web.post(f"/posts/{summary.id}/save", data=form(kind="summary"), headers=LOCAL)
    await web.post(f"/posts/{article_post.id}/save",
                   data=form(interest="5", factuality="4", feedback="Worth it."), headers=LOCAL)
    ratings = (await session.scalars(
        select(ArticleRating).where(ArticleRating.article_id == article_post.article_id)
        .order_by(ArticleRating.id))).all()
    assert [(r.interest, r.feedback_text) for r in ratings] == [(4, None), (5, "Worth it.")]
