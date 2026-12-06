from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select

from hub.curator.models import ArticleRating, ArticleScore, Topic, Trend
from hub.curator.scoring import (
    NO_TOPIC,
    OllamaClient,
    build_messages,
    combined_score,
    eligible_pool,
    keywords_in,
    parse_reply,
    pick_batch,
    rating_examples,
    reply_schema,
    score_pending,
    trend_boost_for,
)
from hub.curator.words import tokens
from tests.curator.conftest import (
    NOW,
    make_article,
    make_rated_source,
    make_source,
    mock_client,
    no_embedding,
)

TOPICS = ["Federal Reserve Policy", "Texas News"]


def test_combined_score_bounds_and_weights():
    assert combined_score(1, 0, 0) == 0
    assert combined_score(5, 1, 1) == 100
    assert combined_score(5, 0, 1) == 80  # relevance 40 + reliability 40
    assert combined_score(3, 0, 0.5) == 40  # 20 + 20
    assert combined_score(5, 0, 0) == 40  # relevance alone
    assert combined_score(1, 0, 1) == 40  # reliability alone
    assert combined_score(1, 1, 0) == 20  # a trend alone
    # The boost and the reliability are clamped, whatever the caller passes.
    assert combined_score(5, 7, 7) == 100
    assert combined_score(1, -1, -1) == 0


def test_the_suggestion_threshold_is_reachable():
    # The spec's formula maxed at 42 against a threshold of 65.
    assert combined_score(4, 0.5, 0.9) > 65


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"relevance": 4, "topic": "Texas News", "reasoning": "ok"}, (4, "Texas News")),
        ({"relevance": 4.0, "topic": "texas news", "reasoning": ""}, (4, "Texas News")),
        ({"relevance": 3, "topic": NO_TOPIC, "reasoning": "x"}, (3, None)),
        ({"relevance": 3, "topic": "Sports", "reasoning": "x"}, (3, None)),
        # A model that still volunteers a factuality answer is simply not listened to.
        ({"relevance": 5, "factuality": 1, "topic": "Texas News", "reasoning": "x"},
         (5, "Texas News")),
    ],
)
def test_parse_reply_accepts_usable_answers(reply, expected):
    parsed = parse_reply(json.dumps(reply), TOPICS)
    assert (parsed.relevance, parsed.topic) == expected
    assert not hasattr(parsed, "factuality")


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[1, 2]",
        json.dumps({"relevance": 6, "topic": "none", "reasoning": ""}),
        json.dumps({"relevance": 0, "topic": "none", "reasoning": ""}),
        json.dumps({"relevance": 3.5, "topic": "none", "reasoning": ""}),
        json.dumps({"relevance": "4", "topic": "none", "reasoning": ""}),
        json.dumps({"relevance": True, "topic": "none", "reasoning": ""}),
        json.dumps({"topic": "none", "reasoning": ""}),
    ],
)
def test_parse_reply_refuses_anything_not_exactly_usable(raw):
    # Never guessed: an invented score would be trained on later.
    assert parse_reply(raw, TOPICS) is None


def test_schema_constrains_topic_to_known_names():
    schema = reply_schema(TOPICS)
    assert schema["properties"]["topic"]["enum"] == [*TOPICS, NO_TOPIC]
    assert schema["properties"]["relevance"]["maximum"] == 5
    # Trust comes from the outlet's outside rating; the model is not asked.
    assert "factuality" not in schema["properties"]
    assert schema["required"] == ["relevance", "topic", "shelf_life", "reasoning"]
    assert schema["properties"]["shelf_life"]["enum"] == ["news", "lasting"]


def test_shelf_life_is_read_or_left_unknown_never_guessed():
    lasting = parse_reply('{"relevance": 4, "topic": "none", "shelf_life": "Lasting", "reasoning": ""}', TOPICS)
    assert lasting.shelf_life == "lasting"
    for odd in ('"evergreen"', '""', "true", "3"):
        reply = parse_reply(f'{{"relevance": 4, "topic": "none", "shelf_life": {odd}, "reasoning": ""}}', TOPICS)
        assert reply is not None and reply.shelf_life is None, odd
    missing = parse_reply('{"relevance": 4, "topic": "none", "reasoning": ""}', TOPICS)
    assert missing is not None and missing.shelf_life is None, "the score itself is still usable"


def _trend(name, rank):
    return Trend(source="google", name=name, rank=rank, detected_at=NOW)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Jerome Powell signals a pause", (1.0, "jerome powell")),
        ("Powell's Books opens a new store", (0.0, None)),  # needs both words
        ("Houston Texans win in overtime", (0.75, "texans")),
        ("The NBA season starts", (0.0, None)),  # single short word: too ambiguous
        ("Nothing to see", (0.0, None)),
    ],
)
def test_trend_boost(text, expected):
    trends = [_trend("jerome powell", 1), _trend("texans", 15), _trend("nba", 2)]
    assert trend_boost_for(text, trends) == expected


def test_trend_boost_prefers_the_higher_ranked_match():
    trends = [_trend("hurricane milton", 30), _trend("florida hurricane", 3)]
    assert trend_boost_for("Florida hurricane Milton landfall", trends) == (
        1.0, "florida hurricane"
    )


# --- The prompt --------------------------------------------------------------


async def test_examples_come_from_ratings_with_feedback(session):
    source = await make_source(session)
    liked = await make_article(session, source, "Fed minutes released")
    disliked = await make_article(session, source, "Celebrity gossip")
    silent = await make_article(session, source, "No feedback here")
    session.add_all([
        ArticleRating(article_id=liked.id, interest=5, factuality=5,
                      feedback_text="Primary source on rates.", created_at=NOW),
        ArticleRating(article_id=disliked.id, interest=1, factuality=2,
                      feedback_text="Not news.", created_at=NOW),
        ArticleRating(article_id=silent.id, interest=5, factuality=5,
                      feedback_text=None, created_at=NOW),
    ])
    await session.commit()

    examples = await rating_examples(session)
    assert [(e.title, e.feedback) for e in examples] == [
        ("Fed minutes released", "Primary source on rates."),
        ("Celebrity gossip", "Not news."),
    ]

    topic = Topic(name="Federal Reserve Policy", category="Economy", keywords=["fed"])
    messages = build_messages(liked, [topic], examples)
    assert "Primary source on rates." in messages[0]["content"]
    assert "Federal Reserve Policy [Economy]" in messages[0]["content"]
    system, user = messages[0]["content"], messages[1]["content"]
    # The model judges relevance only: no trust question, no credibility hint,
    # no factuality in the examples of what the reader liked.
    assert "factuality" not in (system + user).lower()
    assert "credibility" not in user.lower()
    assert "interest 5/5. Reader said: Primary source on rates." in system
    assert "Source: Test Feed" in user


# --- A scoring run against a fake Ollama -------------------------------------


def ollama_replying(*replies, status=200):
    """A fake Ollama answering each request with the next reply in turn."""
    queue = list(replies)
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return httpx.Response(status, json={"message": {"role": "assistant", "content": content}})

    return no_embedding(handler), requests


GOOD = {"relevance": 5, "topic": "Federal Reserve Policy",
        "reasoning": "On topic."}


async def test_score_pending_scores_and_files_under_topic(session, settings):
    source = await make_rated_source(session)
    session.add(Topic(name="Federal Reserve Policy", category="Economy", is_active=True))
    session.add(_trend("jerome powell", 1))
    await session.commit()
    article = await make_article(session, source, "Jerome Powell holds rates")
    handler, requests = ollama_replying(GOOD)

    async with mock_client(no_embedding(handler)) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)

    assert report.scored == 1
    score = await session.scalar(select(ArticleScore))
    assert (score.relevance, score.trend_boost) == (5, 1.0)
    # The test outlet is rated 0.9 reliable, and the score counts that.
    assert score.source_reliability == 0.9
    assert score.combined_score == combined_score(5, 1.0, 0.9)
    assert score.trending_match == "jerome powell"
    assert score.model_version == settings.ollama_model
    await session.refresh(article)
    assert article.category == "Economy"
    # Structured output, deterministic.
    assert requests[0]["format"]["type"] == "object"
    assert requests[0]["options"]["temperature"] == 0
    assert requests[0]["stream"] is False


async def test_malformed_reply_leaves_article_unscored(session, settings):
    source = await make_rated_source(session)
    await make_article(session, source, "One")
    await make_article(session, source, "Two")
    handler, _ = ollama_replying("I think this is a 4/5", {**GOOD, "relevance": 9})

    async with mock_client(no_embedding(handler)) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)

    assert (report.scored, report.rejected) == (0, 2)
    assert await session.scalar(select(func.count(ArticleScore.id))) == 0


async def test_duplicates_and_scored_articles_are_not_rescored(session, settings):
    source = await make_rated_source(session)
    original = await make_article(session, source, "Original")
    await make_article(session, source, "Copy", duplicate_of_id=original.id)
    handler, requests = ollama_replying(GOOD)

    async with mock_client(no_embedding(handler)) as client:
        ollama = OllamaClient(client, settings)
        await score_pending(session, ollama, limit=10, now=NOW)
        second = await score_pending(session, ollama, limit=10, now=NOW)

    assert len(requests) == 1
    assert second.scored == 0


async def test_rescoring_overwrites_rather_than_duplicates(session, settings):
    from hub.curator.scoring import ScoreReply, save_score

    source = await make_rated_source(session)
    article = await make_article(session, source, "Story")
    for relevance in (2, 5):
        await save_score(session, article, ScoreReply(relevance, None, ""),
                         topics_by_name={}, trends=[], model_version="m", now=NOW,
                         source_reliability=0.9)
        await session.commit()
    scores = (await session.scalars(select(ArticleScore))).all()
    assert len(scores) == 1
    assert scores[0].relevance == 5


async def test_ollama_down_stops_the_run_after_three(session, settings):
    source = await make_rated_source(session)
    for i in range(3):
        await make_article(session, source, f"Story {i}")
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ConnectError("refused")

    async with mock_client(no_embedding(handler)) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, now=NOW)
    # The article is not at fault, so the run tries on -- until three in a row.
    assert len(calls) == 3
    assert "Is it running" in report.stopped


async def test_missing_model_stops_the_run_with_the_pull_command(session, settings):
    source = await make_rated_source(session)
    for n in range(4):
        await make_article(session, source, f"Story {n}")
    async with mock_client(lambda r: httpx.Response(404, json={"error": "not found"})) as c:
        report = await score_pending(session, OllamaClient(c, settings), limit=10, now=NOW)
    assert f"ollama pull {settings.ollama_model}" in report.stopped
    assert report.unavailable == 3, "three in a row stop the run; the fourth is not tried"


async def test_one_ollama_failure_is_not_reported_as_a_stop(session, settings):
    source = await make_rated_source(session)
    for n in range(3):
        await make_article(session, source, f"Story {n}")
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"message": {"content": json.dumps(
            {"relevance": 4, "topic": "none", "reasoning": "ok"})}})

    async with mock_client(no_embedding(handler)) as c:
        report = await score_pending(session, OllamaClient(c, settings), limit=10, now=NOW)
    assert (report.scored, report.unavailable) == (2, 1)
    assert report.stopped is None, "the run carried on, so it did not stop"
    assert "Could not reach Ollama" in report.unavailable_error


async def test_newest_articles_are_scored_first(session, settings):
    source = await make_rated_source(session)
    await make_article(session, source, "Old", fetched_at=NOW - timedelta(days=2))
    await make_article(session, source, "New", fetched_at=NOW)
    handler, requests = ollama_replying(GOOD)
    async with mock_client(no_embedding(handler)) as client:
        await score_pending(session, OllamaClient(client, settings), limit=1, now=NOW)
    assert "Title: New" in requests[0]["messages"][1]["content"]


async def test_score_dry_run_writes_nothing(session, settings):
    source = await make_rated_source(session)
    await make_article(session, source, "Story")
    handler, _ = ollama_replying(GOOD)
    async with mock_client(no_embedding(handler)) as client:
        report = await score_pending(
            session, OllamaClient(client, settings), limit=10, dry_run=True, now=NOW
        )
    assert report.scored == 1
    assert await session.scalar(select(func.count(ArticleScore.id))) == 0


# --- Choosing the batch ------------------------------------------------------


def test_keyword_phrase_needs_every_word():
    assert keywords_in(tokens("Jerome Powell speaks"), ["jerome powell"])
    assert not keywords_in(tokens("Powell's Books opens"), ["jerome powell"])
    assert keywords_in(tokens("The Fed holds"), ["fed"])
    assert not keywords_in(tokens("Nothing here"), None)


def _topic(name, *keywords):
    return Topic(name=name, keywords=list(keywords), is_active=True)


async def test_batch_includes_every_topic_with_a_candidate(session):
    source = await make_rated_source(session)
    for i in range(5):
        await make_article(session, source, f"Fed decision {i}",
                           fetched_at=NOW - timedelta(minutes=i))
    texas = await make_article(session, source, "Austin council votes",
                               fetched_at=NOW - timedelta(days=3))
    topics = [_topic("Fed", "fed"), _topic("Texas", "austin"), _topic("Space", "nasa")]

    batch = pick_batch(await eligible_pool(session), 3, topics)

    assert len(batch) == 3
    assert texas.id in {a.id for a in batch}


async def test_rare_topic_is_not_starved_by_a_shared_match(session):
    source = await make_rated_source(session)
    both = await make_article(session, source, "Weird fed story",
                              fetched_at=NOW - timedelta(days=1))
    fed = await make_article(session, source, "Fed holds rates")
    topics = [_topic("Fed", "fed"), _topic("Weird News", "weird")]

    batch = pick_batch(await eligible_pool(session), 2, topics)

    assert {a.id for a in batch} == {both.id, fed.id}


async def test_topics_without_candidates_leave_slots_to_the_newest(session):
    source = await make_rated_source(session)
    old = await make_article(session, source, "Old", fetched_at=NOW - timedelta(days=2))
    new = await make_article(session, source, "New", fetched_at=NOW)

    batch = pick_batch(await eligible_pool(session), 2, [_topic("Space", "nasa")])

    assert [a.id for a in batch] == [new.id, old.id]


async def test_batch_never_exceeds_the_limit(session):
    source = await make_rated_source(session)
    await make_article(session, source, "Fed news")
    await make_article(session, source, "Austin news")
    topics = [_topic("Fed", "fed"), _topic("Texas", "austin")]
    assert len(pick_batch(await eligible_pool(session), 1, topics)) == 1
