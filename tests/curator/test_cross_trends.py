"""The Local view, and topics trending on several boards."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx

from hub.curator import crosstrends
from hub.curator import trends as trend_service
from hub.curator.models import Trend, TrendCluster
from hub.curator.scoring import trend_boost_for
from tests.curator.conftest import NOW, make_article, make_source, mock_client

LOCAL = {"origin": "http://127.0.0.1:8001"}


def _trend(source, name, rank=1, category="news", url=None, **kw):
    return Trend(source=source, name=name, rank=rank, category=category, url=url,
                 detected_at=kw.pop("detected_at", NOW), **kw)


# --- The Local view --------------------------------------------------------------


async def test_local_boards_have_their_own_view(session):
    session.add_all([
        _trend("googlenews-local-austin", "Rodeo road closures", category="local"),
        _trend("googlenews-nation", "Senate vote", category="politics"),
        _trend("bluesky", "Cat video", category="general"),
    ])
    await session.commit()
    assert {b.key for b in await trend_service.boards(session, lens="local", now=NOW)} == {"googlenews-local-austin"}
    assert {b.key for b in await trend_service.boards(session, lens="news", now=NOW)} == {"googlenews-nation"}
    everything = {b.key for b in await trend_service.boards(session, lens="all", now=NOW)}
    assert everything == {"googlenews-local-austin", "googlenews-nation", "bluesky"}


# --- Finding the same topic on several boards --------------------------------

VECTORS = {"Powell speaks on rates": [1.0, 0.0, 0.0, 0.0], "Fed chair Powell hints at a cut": [0.95, 0.1, 0.0, 0.0],
           "#Powell": [0.9, 0.2, 0.0, 0.0], "Cat video goes viral": [0.0, 1.0, 0.0, 0.0],
           "Rodeo parking": [0.0, 0.0, 1.0, 0.0], "Jobs report out Friday": [0.6, 0.0, 0.0, 0.8]}


def _fake_ollama(*, unrelated=(), topic="Powell and the rate cut", embed_status=200, chat_breaks=False):
    calls = {"embed": 0, "chat": 0}

    def handler(request):
        body = json.loads(request.content)
        if request.url.path == "/api/embed":
            calls["embed"] += 1
            if embed_status != 200:
                return httpx.Response(embed_status, json={"error": "model not found"})
            return httpx.Response(200, json={"embeddings": [VECTORS.get(t, [0.0, 0.0, 0.0, 1.0]) for t in body["input"]]})
        calls["chat"] += 1
        if chat_breaks:
            return httpx.Response(200, json={"message": {"content": "nonsense"}})
        return httpx.Response(200, json={"message": {"content": json.dumps({"topic": topic, "unrelated": list(unrelated)})}})

    return handler, calls


async def _boards(session):
    session.add_all([
        _trend("bluesky", "Powell speaks on rates", 1, "general"),
        _trend("bluesky", "Cat video goes viral", 2, "general"),
        _trend("googlenews-world", "Fed chair Powell hints at a cut", 3, "news", url="https://g/2"),
        _trend("mastodon-tags", "#Powell", 1, "general"),
        _trend("googlenews-local-austin", "Rodeo parking", 1, "local"),
        _trend("googlenews-nation", "Jobs report out Friday", 4, "news", url="https://g/1"),
    ])
    await session.commit()


def test_vectors_link_across_boards_but_never_within_one():
    items = [_trend("a", "x"), _trend("a", "y"), _trend("b", "z")]
    same = [[1.0, 0.0], [1.0, 0.0], [1.0, 0.0]]
    assert crosstrends.group_by_vectors(items, same, 0.75) == [[0, 1, 2]]
    # Two items of one board are only ever joined through another board's item.
    apart = [[1.0, 0.0], [0.0, 1.0], [0.0, 1.0]]
    assert crosstrends.group_by_vectors(items, apart, 0.75) == [[1, 2]]


def test_word_matching_fallback_needs_two_shared_words_or_one_whole_long_name():
    items = [_trend("a", "Jerome Powell speaks"), _trend("b", "Powell, Jerome on rates"),
             _trend("c", "Powell"), _trend("d", "Powell's Books opens"), _trend("e", "#caturday")]
    assert crosstrends.group_by_words(items) == [[0, 1, 2, 3]]  # c is a whole one-word name, joined by "powell"


async def test_clusters_are_built_named_checked_and_ranked(session, settings):
    await _boards(session)
    handler, calls = _fake_ollama(unrelated=[], topic="Powell and the rate cut")
    async with mock_client(handler) as client:
        report = await crosstrends.build_clusters(session, client, settings, now=NOW)
    assert (report.method, report.clusters) == ("embedding", 1)
    (cluster,) = await trend_service.clusters(session, now=NOW)
    assert cluster.label == "Powell and the rate cut"
    assert sorted(cluster.boards) == ["bluesky", "googlenews-world", "mastodon-tags"] and cluster.platforms == 3
    assert {i.name for i in cluster.items} == {"Powell speaks on rates", "Fed chair Powell hints at a cut", "#Powell"}
    # One embedding call per run, and each item is embedded only once.
    assert calls["embed"] == 1
    again = await crosstrends.build_clusters(session, mock_client(handler), settings, now=NOW + timedelta(hours=1))
    assert calls["embed"] == 1 and again.clusters == 1


async def test_a_member_the_chat_model_rejects_is_dropped_and_a_thin_group_disappears(session, settings):
    await _boards(session)
    names = ["#Powell", "Fed chair Powell hints at a cut", "Powell speaks on rates"]
    # Items arrive board-sorted; reject the two that leave a single board standing.
    handler, _ = _fake_ollama()
    async with mock_client(handler) as client:
        await crosstrends.build_clusters(session, client, settings, now=NOW)
    (cluster,) = await trend_service.clusters(session, now=NOW)
    ids_by_name = {i.name: i.id for i in cluster.items}
    assert set(ids_by_name) == set(names)

    session.expunge_all()
    await session.execute(TrendCluster.__table__.delete())
    await session.commit()
    # Now reject everything but one member: no topic is left on two boards.
    def reject_most(request):
        if request.url.path == "/api/embed":
            return _fake_ollama()[0](request)
        return httpx.Response(200, json={"message": {"content": json.dumps({"topic": "x", "unrelated": [0, 1]})}})
    async with mock_client(reject_most) as client:
        report = await crosstrends.build_clusters(session, client, settings, now=NOW)
    assert report.clusters == 0


async def test_a_chat_model_that_cannot_answer_does_not_lose_the_topic(session, settings):
    await _boards(session)
    handler, _ = _fake_ollama(chat_breaks=True)
    async with mock_client(handler) as client:
        report = await crosstrends.build_clusters(session, client, settings, now=NOW)
    assert report.clusters == 1
    (cluster,) = await trend_service.clusters(session, now=NOW)
    assert cluster.label == "#Powell" or "Powell" in cluster.label


async def test_without_the_embedding_model_it_falls_back_to_words_and_says_so(session, settings):
    await _boards(session)
    handler, _ = _fake_ollama(embed_status=404)
    async with mock_client(handler) as client:
        report = await crosstrends.build_clusters(session, client, settings, now=NOW)
    assert report.method == "words" and f"ollama pull {settings.embed_model}" in report.note
    assert report.clusters == 1
    (cluster,) = await trend_service.clusters(session, now=NOW)
    assert cluster.method == "words"


async def test_wider_topics_rank_first_and_one_board_is_not_a_cluster(session):
    for label, boards, platforms in [("Narrow", ["googlenews-nation", "googlenews-world"], 1),
                                     ("Wide", ["bluesky", "mastodon-tags", "googlenews-nation"], 3),
                                     ("Lone", ["bluesky"], 1)]:
        members = []
        for b in boards:
            t = _trend(b, f"{label} item")
            session.add(t)
            await session.flush()
            members.append(t.id)
        session.add(TrendCluster(detected_at=NOW, label=label, boards=boards, platforms=platforms,
                                 members=members, score=platforms * 1000 + len(boards) * 100))
    await session.commit()
    assert [c.label for c in await trend_service.clusters(session, now=NOW)] == ["Wide", "Narrow"]


# --- Extra focus -------------------------------------------------------------


async def test_a_widely_trending_topic_gets_the_full_boost_and_two_boards_a_lesser_one(session):
    session.add_all([
        TrendCluster(detected_at=NOW, label="Powell rate cut", boards=["a", "b", "c"], platforms=3, members=[], score=1),
        TrendCluster(detected_at=NOW, label="Rodeo parking", boards=["a", "b"], platforms=2, members=[], score=1),
    ])
    await session.commit()
    found = await trend_service.cluster_trends(session, NOW, window=timedelta(hours=48), wide=3)
    assert trend_boost_for("Powell signals a rate cut", found) == (1.0, "Powell rate cut")
    assert trend_boost_for("Rodeo parking is a mess", found) == (0.75, "Rodeo parking")
    assert trend_boost_for("Powell speaks", found)[0] == 0.0  # not every word of the label


async def test_articles_matching_a_wide_topic_get_a_badge_and_the_sidebar_lists_it(web, session):
    source = await make_source(session, "Reuters")
    await make_article(session, source, "Powell signals a rate cut")
    await make_article(session, source, "Unrelated gardening tips")
    t1, t2 = _trend("bluesky", "Powell speaks", 1), _trend("googlenews-nation", "Powell on rates", 2)
    session.add_all([t1, t2])
    await session.flush()
    from hub.curator.timeutils import utcnow

    session.add(TrendCluster(detected_at=utcnow(), label="Powell rate cut", boards=["bluesky", "googlenews-nation"],
                             platforms=2, members=[t1.id, t2.id], score=2200))
    await session.commit()
    page = (await web.get("/?days=0")).text
    assert "Trending widely" in page and "Powell rate cut" in page
    assert page.count("trending on 2 boards") == 1  # only the matching article
    across = (await web.get("/trends?lens=across")).text
    assert "On 2 boards across 2 platforms" in across and "Powell speaks" in across
