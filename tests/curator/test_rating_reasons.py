"""The pick box of reasons on a rating: what is stored, what is refused, where it shows."""

from __future__ import annotations

import os
from datetime import timedelta

import pytest
from markupsafe import escape
from sqlalchemy import select, text

from hub.curator import posting
from hub.curator.articles import RatingRejected, rate_article, reasons_from, set_reasons
from hub.curator.models import RATING_REASONS, REASON_GROUPS, ArticleRating, PublishedPost
from hub.curator.scoring import build_messages, rating_examples
from tests.curator import test_posts_page
from tests.curator.conftest import NOW, make_article, make_source
from tests.curator.test_posts_page import _draft, form, fresh

LOCAL = {"origin": "http://127.0.0.1:8001"}

#: The Posts page tests' fake droplet, as a fixture here too.
droplet = test_posts_page.droplet


def test_the_reason_list_is_fixed_and_unique():
    assert len(RATING_REASONS) == len(set(RATING_REASONS))
    assert "good analysis" in RATING_REASONS and "too much opinion" in RATING_REASONS


def test_every_reason_is_in_exactly_one_group():
    grouped = [reason for _, reasons in REASON_GROUPS for reason in reasons]
    assert sorted(grouped) == sorted(RATING_REASONS)
    assert [name for name, _ in REASON_GROUPS] == [
        "About the story", "How it made me feel", "Why not"]
    feelings = dict(REASON_GROUPS)["How it made me feel"]
    assert "infuriating" in feelings and "funny" in feelings


def test_picks_are_kept_in_order_without_repeats():
    assert reasons_from(["factual", "clickbait", "factual"]) == ["factual", "clickbait"]
    assert reasons_from(None) == [] and reasons_from([]) == []


def test_an_unknown_reason_is_refused():
    with pytest.raises(RatingRejected, match="Unknown reason"):
        reasons_from(["factual", "made up"])


async def test_a_rating_stores_its_reasons(session):
    source = await make_source(session, "Reasons Feed")
    article = await make_article(session, source, "A story")
    await rate_article(session, article.id, 4, 4, "", reasons=["good analysis"], now=NOW)
    await session.commit()

    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article.id))
    assert stored == ["good analysis"]


async def test_a_rating_with_no_reasons_stores_none(session):
    source = await make_source(session, "Quiet Feed")
    article = await make_article(session, source, "Another story")
    await rate_article(session, article.id, 3, 3, "just a note", now=NOW)
    await session.commit()

    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article.id))
    assert stored is None


async def test_an_unknown_reason_stores_no_rating(session):
    source = await make_source(session, "Refused Feed")
    article = await make_article(session, source, "Refused story")
    with pytest.raises(RatingRejected):
        await rate_article(session, article.id, 2, 2, "", reasons=["nope"], now=NOW)
    count = await session.scalar(select(ArticleRating.id).where(
        ArticleRating.article_id == article.id))
    assert count is None


async def test_rejecting_as_not_worth_posting_records_the_reasons(session):
    source = await make_source(session, "Reject Feed")
    article = await make_article(session, source, "Rejected story")
    post = PublishedPost(article_id=article.id, idempotency_key="reason-key", status="draft")
    session.add(post)
    await session.commit()

    await posting.reject(session, post, "", not_newsworthy=True,
                         reasons=["too local", "old news"])

    rating = await session.scalar(select(ArticleRating).where(
        ArticleRating.article_id == article.id))
    assert rating.interest == 2
    assert rating.reasons == ["too local", "old news"]


async def test_the_rate_form_stores_the_ticked_reasons(web, session):
    source = await make_source(session, "Form Feed")
    article = await make_article(session, source, "Form story")
    await session.commit()
    article_id = article.id

    response = await web.post(
        f"/articles/{article_id}/rate", headers=LOCAL,
        data={"interest": "5", "factuality": "4", "feedback": "",
              "reasons": ["good analysis", "factual"]},
    )
    assert response.status_code == 303

    await session.rollback()
    session.expire_all()
    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article_id))
    assert stored == ["good analysis", "factual"]


async def test_no_reasons_is_a_real_null_not_the_text_null(session):
    # Plain JSON writes None as 'null', which IS NULL does not see: every rating
    # without reasons would then count as having some.
    source = await make_source(session, "Null Feed")
    article = await make_article(session, source, "Null story")
    await rate_article(session, article.id, 3, 3, "", now=NOW)
    await session.commit()
    raw = await session.scalar(text(
        "SELECT reasons IS NULL FROM curator_article_ratings WHERE article_id = :id"), {"id": article.id})
    assert raw == 1


async def test_reasons_alone_make_a_rating_an_example_for_the_model(session):
    source = await make_source(session, "Example Feed")
    liked = await make_article(session, source, "Fed minutes released")
    bare = await make_article(session, source, "Just a number")
    await rate_article(session, liked.id, 5, 4, "", reasons=["good analysis", "factual"], now=NOW)
    await rate_article(session, bare.id, 5, 4, "", now=NOW)
    await session.commit()

    examples = await rating_examples(session)
    assert [(e.title, e.reasons) for e in examples] == [("Fed minutes released", ["good analysis"])]
    system = build_messages(liked, [], examples)[0]["content"]
    assert "interest 5/5. Reasons: good analysis." in system
    # No trust hint reaches the model: it judges relevance only.
    assert "factual" not in system.lower()


async def test_trust_reasons_alone_do_not_make_an_example(session):
    source = await make_source(session, "Trust Feed")
    article = await make_article(session, source, "Trust only")
    await rate_article(session, article.id, 1, 1, "", reasons=["not factual"], now=NOW)
    await session.commit()
    assert await rating_examples(session) == []


async def test_reasons_on_a_reject_without_the_tick_are_refused(web, session, droplet):
    post = await _draft(session)
    post_id, article_id = post.id, post.article_id
    response = await web.post(f"/posts/{post_id}/reject", headers=LOCAL,
                              data={"reason": "", "reasons": ["too local"]})
    assert response.status_code == 303 and "error=" in response.headers["location"]
    assert (await fresh(session, post_id)).status == "draft"
    assert await session.scalar(select(ArticleRating.id).where(
        ArticleRating.article_id == article_id)) is None


async def test_a_bad_reason_on_a_reject_is_a_message_not_a_crash(web, session, droplet):
    post = await _draft(session)
    response = await web.post(f"/posts/{post.id}/reject", headers=LOCAL,
                              data={"not_newsworthy": "on", "reasons": ["made up"]})
    assert response.status_code == 303 and "Unknown+reason" in response.headers["location"]


async def test_reasons_on_a_draft_without_an_interest_are_refused(web, session, droplet):
    post = await _draft(session)
    post_id, article_id = post.id, post.article_id
    response = await web.post(f"/posts/{post_id}/save", headers=LOCAL,
                              data=form(reasons=["interesting story"]))
    assert "error=" in response.headers["location"]
    assert await session.scalar(select(ArticleRating.id).where(
        ArticleRating.article_id == article_id)) is None

    await web.post(f"/posts/{post_id}/save", headers=LOCAL,
                   data=form(interest="4", factuality="4", reasons=["interesting story"]))
    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article_id))
    assert stored == ["interesting story"]


async def test_the_draft_form_does_not_pretick_an_old_ratings_reasons(web, session, droplet):
    # Its interest box starts blank, so pre-ticked reasons would either be
    # refused on every Save or carried silently into a new rating.
    post = await _draft(session)
    await rate_article(session, post.article_id, 4, 4, "", reasons=["too local"], now=NOW)
    await session.commit()
    page = (await web.get("/posts")).text
    assert "(too local)" in page
    assert 'value="too local" checked' not in page


async def test_the_articles_page_offers_every_reason(web, session):
    source = await make_source(session, "Page Feed")
    await make_article(session, source, "Page story")
    await session.commit()

    response = await web.get("/?days=0")
    assert response.status_code == 200
    for reason in RATING_REASONS:
        assert f'value="{escape(reason)}"' in response.text
    for group, _ in REASON_GROUPS:
        assert group in response.text


async def test_a_reason_with_an_apostrophe_survives_the_form(web, session):
    source = await make_source(session, "Apostrophe Feed")
    article = await make_article(session, source, "Following story")
    await session.commit()
    article_id = article.id

    await web.post(f"/articles/{article_id}/rate", headers=LOCAL,
                   data={"interest": "5", "factuality": "4", "reasons": ["story I'm following"]})
    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article_id))
    assert stored == ["story I'm following"]


# --- Clean-up: reasons added to a rating already made -----------------------


async def _rated(session, title, interest=5, note="Shared it.", when=NOW):
    source = await make_source(session, f"Clean {title}")
    article = await make_article(session, source, title)
    await rate_article(session, article.id, interest, 4, note, now=when)
    await session.commit()
    return article.id


async def test_updating_reasons_changes_the_latest_rating_in_place(session):
    article_id = await _rated(session, "Old shared story")
    await set_reasons(session, article_id, ["story I'm following", "funny"],
                      interest="5", factuality="4", feedback="Shared it.")

    rows = (await session.scalars(select(ArticleRating).where(
        ArticleRating.article_id == article_id))).all()
    assert len(rows) == 1, "no new row: the rating keeps its date"
    assert rows[0].reasons == ["story I'm following", "funny"]
    assert (rows[0].interest, rows[0].created_at, rows[0].feedback_text) == (5, NOW, "Shared it.")


async def test_updating_reasons_touches_only_the_newest_rating(session):
    article_id = await _rated(session, "Rated twice", interest=3, when=NOW - timedelta(days=9))
    await rate_article(session, article_id, 5, 4, "", now=NOW)
    await session.commit()
    await set_reasons(session, article_id, ["high stakes"])

    rows = (await session.scalars(select(ArticleRating).where(
        ArticleRating.article_id == article_id).order_by(ArticleRating.created_at))).all()
    assert [(r.interest, r.reasons) for r in rows] == [(3, None), (5, ["high stakes"])]


async def test_clearing_reasons_stores_null(session):
    article_id = await _rated(session, "Cleared story")
    await set_reasons(session, article_id, ["funny"])
    await set_reasons(session, article_id, [])
    raw = await session.scalar(text(
        "SELECT reasons IS NULL FROM curator_article_ratings WHERE article_id = :id"), {"id": article_id})
    assert raw == 1


async def test_reasons_need_a_rating_to_update(session):
    source = await make_source(session, "Unrated Clean")
    article = await make_article(session, source, "Never rated")
    with pytest.raises(RatingRejected, match="no rating yet"):
        await set_reasons(session, article.id, ["funny"])


@pytest.mark.parametrize("changed, word", [
    ({"interest": "3"}, "interest"),
    ({"factuality": "2"}, "factuality"),
    ({"feedback": "A different note"}, "note"),
])
async def test_a_changed_score_or_note_is_refused_not_dropped(session, changed, word):
    article_id = await _rated(session, f"Changed {word}")
    form_fields = {"interest": "5", "factuality": "4", "feedback": "Shared it.", **changed}
    with pytest.raises(RatingRejected, match=word):
        await set_reasons(session, article_id, ["funny"], **form_fields)
    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article_id))
    assert stored is None


async def test_a_note_sent_back_with_windows_line_breaks_is_unchanged(session):
    article_id = await _rated(session, "Two line note", note="Line one.\nLine two.")
    await set_reasons(session, article_id, ["funny"], interest="5", factuality="4",
                      feedback="Line one.\r\nLine two.")
    stored = await session.scalar(select(ArticleRating.reasons).where(
        ArticleRating.article_id == article_id))
    assert stored == ["funny"]


async def test_the_clean_up_list_holds_rated_stories_without_reasons_of_any_age(web, session):
    old = await _rated(session, "A month old", when=NOW - timedelta(days=30))
    done = await _rated(session, "Already has reasons")
    await set_reasons(session, done, ["funny"])
    source = await make_source(session, "Clean unrated")
    unrated = (await make_article(session, source, "Not rated at all")).id
    await session.commit()

    page = (await web.get("/?rated=noreasons")).text
    # By row anchor: outlet names also appear in the page's agency list.
    assert f'id="a{old}"' in page
    assert f'id="a{done}"' not in page and f'id="a{unrated}"' not in page
    assert '/?rated=noreasons">1 without reasons' in page
    assert f'formaction="/articles/{old}/reasons"' in page


async def test_the_reasons_only_button_saves_through_the_form(web, session):
    article_id = await _rated(session, "Form clean-up")
    response = await web.post(
        f"/articles/{article_id}/reasons", headers=LOCAL,
        data={"interest": "5", "factuality": "4", "feedback": "Shared it.",
              "reasons": ["worth sharing"], "next": "/?rated=noreasons"},
    )
    assert response.status_code == 303 and "Reasons+updated" in response.headers["location"]
    await session.rollback()
    session.expire_all()
    rows = (await session.scalars(select(ArticleRating).where(
        ArticleRating.article_id == article_id))).all()
    assert [(r.reasons, r.created_at) for r in rows] == [(["worth sharing"], NOW)]


async def test_the_clean_up_list_opens_each_rating_box(web, session):
    await _rated(session, "Open box story")
    page = (await web.get("/?rated=noreasons")).text
    assert '<details class="rate" open>' in page


# --- The drop-down ------------------------------------------------------------------


async def test_the_picker_is_a_closed_drop_down_naming_saved_reasons(web, session):
    article_id = await _rated(session, "Drop-down story")
    await set_reasons(session, article_id, ["good analysis", "funny", "sad", "too local", "clickbait"])
    page = (await web.get("/?days=0")).text
    assert '<details class="reason-picker" >' in page, "closed unless asked"
    assert "good analysis, funny, sad +2 more" in page
    assert page.count('class="reason-group"') == len(REASON_GROUPS)


async def test_the_picker_opens_on_the_clean_up_list(web, session):
    await _rated(session, "Open picker story")
    page = (await web.get("/?rated=noreasons")).text
    assert '<details class="reason-picker" open>' in page


def test_static_files_are_versioned_by_their_modification_time(tmp_path, monkeypatch):
    from hub.curator import web as web_module

    monkeypatch.setattr(web_module, "STATIC_DIR", tmp_path)
    sheet = tmp_path / "curator.css"
    sheet.write_text("a {}")
    os.utime(sheet, (1_000, 1_000))
    first = web_module.static_url("curator.css")
    os.utime(sheet, (2_000, 2_000))
    assert first == "/static/curator.css?v=1000"
    assert web_module.static_url("curator.css") == "/static/curator.css?v=2000"
    assert web_module.static_url("missing.css") == "/static/missing.css"


async def test_pages_link_the_versioned_stylesheet(web):
    page = (await web.get("/")).text
    assert 'href="/static/curator.css?v=' in page
