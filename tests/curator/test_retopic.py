"""Re-filing stored articles under the current topics: topic only, read first."""

from __future__ import annotations

import json

import httpx
from sqlalchemy import select

from hub.curator import retopic as retopic_module
from hub.curator.models import Article, ArticleRating, ArticleScore, PublishedPost, Topic
from hub.curator.scoring import OllamaClient
from tests.curator.conftest import NOW, make_article, make_source, mock_client


async def _topics(session):
    topics = {
        name: Topic(name=name, category=name, description=f"About {name}.", keywords=keywords)
        for name, keywords in {
            "Health": ["hospital", "medicare", "vaccine"],
            "Science and Technology": ["research"],
            "Business": ["earnings"],
        }.items()
    }
    session.add_all(topics.values())
    await session.commit()
    return topics


def answering(table):
    """A fake Ollama that files an article by a word in its title."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        user = body["messages"][-1]["content"]
        topic = next((t for word, t in table.items() if word in user.lower()), "none")
        return httpx.Response(200, json={"message": {"content": json.dumps({"topic": topic})}})

    handler.seen = seen
    return handler


async def run(session, settings, handler, **kw):
    async with mock_client(handler) as client:
        return await retopic_module.retopic(session, OllamaClient(client, settings), now=NOW, **kw)


async def _stories(session, topics):
    source = await make_source(session, "Wire")
    flu = await make_article(session, source, "Hospital wards fill as flu spreads", fetched_at=NOW)
    flu.topic_id = topics["Science and Technology"].id
    plain = await make_article(session, source, "Chipmaker reports earnings", fetched_at=NOW)
    plain.topic_id = topics["Business"].id
    untopiced = await make_article(session, source, "Vaccine rollout widens", fetched_at=NOW)
    await session.commit()
    return flu, plain, untopiced


async def test_a_dry_run_reports_the_moves_and_writes_nothing(session, settings):
    topics = await _topics(session)
    flu, _plain, untopiced = await _stories(session, topics)
    report = await run(session, settings, answering({"hospital": "Health", "vaccine": "Health"}),
                       topic_name="Health")
    assert report.considered == 2 and report.changed == 2 and not report.applied
    assert report.moves[("Science and Technology", "Health")] == 1 and report.moves[(None, "Health")] == 1
    await session.refresh(flu)
    await session.refresh(untopiced)
    assert flu.topic_id == topics["Science and Technology"].id and untopiced.topic_id is None


async def test_apply_changes_only_the_topic_and_category(session, settings):
    topics = await _topics(session)
    flu, _plain, untopiced = await _stories(session, topics)
    session.add(ArticleScore(article_id=flu.id, relevance=4, trend_boost=0, combined_score=61.5,
                             shelf_life="news", model_version="m", scored_at=NOW))
    session.add(ArticleRating(article_id=flu.id, interest=5, factuality=4, created_at=NOW))
    await session.commit()
    report = await run(session, settings, answering({"hospital": "Health", "vaccine": "Health"}),
                       topic_name="Health", apply=True)
    assert report.applied and report.changed == 2
    for article in (flu, untopiced):
        await session.refresh(article)
        assert article.topic_id == topics["Health"].id and article.category == "Health"
    score = (await session.scalars(select(ArticleScore).where(ArticleScore.article_id == flu.id))).one()
    assert score.combined_score == 61.5
    assert (await session.scalars(select(ArticleRating))).one().interest == 5


async def test_only_keyword_hits_or_untopiced_articles_are_asked_about(session, settings):
    topics = await _topics(session)
    await _stories(session, topics)
    handler = answering({"hospital": "Health", "vaccine": "Health"})
    await run(session, settings, handler, topic_name="Health")
    asked = " ".join(b["messages"][-1]["content"] for b in handler.seen)
    assert "Chipmaker" not in asked  # a Business story with no Health word is left alone
    await run(session, settings, handler)  # no topic named: everything recent
    assert "Chipmaker" in " ".join(b["messages"][-1]["content"] for b in handler.seen)


async def test_a_story_with_a_post_is_never_moved(session, settings):
    topics = await _topics(session)
    flu, _plain, _untopiced = await _stories(session, topics)
    session.add(PublishedPost(article_id=flu.id, idempotency_key="k1", status="sent"))
    await session.commit()
    report = await run(session, settings, answering({"hospital": "Health"}), topic_name="Health", apply=True)
    await session.refresh(flu)
    assert flu.topic_id == topics["Science and Technology"].id and report.considered == 1


async def test_an_unusable_reply_leaves_the_article_as_it_was(session, settings):
    topics = await _topics(session)
    flu, _plain, _untopiced = await _stories(session, topics)

    def junk(request):
        return httpx.Response(200, json={"message": {"content": json.dumps({"topic": "Sports"})}})

    report = await run(session, settings, junk, topic_name="Health", apply=True)
    assert report.failed == 2 and report.changed == 0
    await session.refresh(flu)
    assert flu.topic_id == topics["Science and Technology"].id


async def test_a_pc_that_is_off_stops_the_run_with_a_reason(session, settings):
    await _stories(session, await _topics(session))

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    report = await run(session, settings, down, topic_name="Health", apply=True)
    assert report.stopped and "Ollama" in report.stopped and report.changed == 0


async def test_an_unknown_topic_name_is_refused(session, settings):
    await _topics(session)
    import pytest

    with pytest.raises(ValueError, match="No active topic"):
        await run(session, settings, answering({}), topic_name="Sports")


async def test_seed_adds_health_and_updates_an_unedited_science_description(session, settings):
    from hub.curator.seed import PREVIOUS_DESCRIPTIONS, TOPICS, seed

    science = next(t for t in TOPICS if t["name"] == "Science and Technology")
    session.add(Topic(name="Science and Technology", category="Science & Tech",
                      description=PREVIOUS_DESCRIPTIONS["Science and Technology"][-1]))
    await session.commit()
    await seed(session, settings)
    topics = {t.name: t for t in (await session.scalars(select(Topic))).all()}
    assert topics["Health"].threads_topic == "Health" and "Medicare" in topics["Health"].description
    assert "that is Health" in topics["Science and Technology"].description
    assert topics["Science and Technology"].description == science["description"]
    # An edited description is left alone.
    topics["Science and Technology"].description = "My own words."
    await session.commit()
    await seed(session, settings)
    assert (await session.get(Topic, topics["Science and Technology"].id)).description == "My own words."
    assert (await session.scalars(select(Article))).first() is None
