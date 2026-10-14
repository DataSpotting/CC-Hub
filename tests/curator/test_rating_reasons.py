"""The pick box of reasons on a rating: what is stored, what is refused, where it shows."""

from __future__ import annotations

import pytest
from markupsafe import escape
from sqlalchemy import select, text

from curator import posting
from curator.articles import RatingRejected, rate_article, reasons_from
from curator.models import RATING_REASONS, REASON_GROUPS, ArticleRating, PublishedPost
from curator.scoring import build_messages, rating_examples
from curator.tests import test_posts_page
from curator.tests.conftest import NOW, make_article, make_source
from curator.tests.test_posts_page import _draft, form, fresh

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
        "SELECT reasons IS NULL FROM article_ratings WHERE article_id = :id"), {"id": article.id})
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
