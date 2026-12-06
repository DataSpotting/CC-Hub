"""Shows: the rules that give a video its show, the playlists the pull reads, and the Shows page."""
import pytest
from sqlalchemy import text

from hub.metrics import shows
from hub.metrics.shows import Show
from tests.metrics.test_web import login, site  # noqa: F401 (the fixture)
from tests.metrics.test_youtube_puller import FakeGoogle, rows, run, video

REPORT, PRAXIS, CLASH = Show(1, "Cypher Report", "CypherReport"), Show(2, "Praxis Run", "PraxisRun"), Show(3, "Cypher Clash", None)


def test_a_hashtag_gives_the_show_and_the_rarest_hashtag_wins_over_a_channel_wide_one():
    descriptions = {10: "Out on the line. #CypherReport #praxisrun", 11: "#CypherReport news", 12: "#CypherReport news",
                    13: "no tags here", 14: "#cypherreport"}
    got = shows.assign([REPORT, PRAXIS, CLASH], descriptions, {13: {3}, 14: {3}})
    assert got[10] == PRAXIS  # on one video, where #CypherReport is on four
    assert got[11] == REPORT and got[12] == REPORT
    assert got[13] == CLASH  # no hashtag: the playlist marked as Cypher Clash
    assert got[14] == REPORT  # a hashtag beats a playlist
    assert shows.assign([REPORT], {20: "nothing"}, {}) == {}


def test_what_the_operator_types_is_checked():
    assert shows.clean_tag(" #Praxis_Run ") == "Praxis_Run" and shows.clean_tag(" # ") is None
    others = [REPORT, PRAXIS]
    assert shows.problems("New show", "Fresh", others) == []
    assert "already a show called" in shows.problems("praxis run", None, others)[0]
    assert "already belongs to another show" in shows.problems("New", "praxisRUN", others)[0]
    assert "one word" in shows.problems("New", "two words", others)[0]
    assert shows.problems("Praxis Run", "PraxisRun", others, editing=2) == []  # its own name and tag


async def test_the_pull_reads_the_playlists_and_forgets_one_that_is_gone(migrated):
    fake = FakeGoogle([video("v1"), video("v2"), video("v3")])
    fake.playlists = {"PLa": ("Praxis Run episodes", ["v1", "v2", "vNotOurs"]), "PLb": ("Clips", ["v3"])}
    report = await run(migrated, fake)
    assert report.ok and report.playlists == 2 and "playlists" not in report.skipped
    got = await rows(migrated, "SELECT p.id, p.title, p.item_count, c.external_id FROM youtube_playlist p "
                               "JOIN youtube_playlist_item i ON i.playlist_id = p.id JOIN content_item c ON c.id = i.content_item_id "
                               "ORDER BY p.id, c.external_id")
    assert got == [("PLa", "Praxis Run episodes", 3, "v1"), ("PLa", "Praxis Run episodes", 3, "v2"), ("PLb", "Clips", 1, "v3")]
    del fake.playlists["PLb"]
    fake.playlists["PLa"] = ("Praxis Run episodes", ["v2"])
    await run(migrated, fake)
    assert await rows(migrated, "SELECT playlist_id, COUNT(*) FROM youtube_playlist_item GROUP BY playlist_id") == [("PLa", 1)]
    assert await rows(migrated, "SELECT id FROM youtube_playlist") == [("PLa",)]


async def test_a_refused_playlist_read_does_not_stop_the_pull(migrated):
    fake = FakeGoogle([video("v1")])
    original = fake.handle
    fake.handle = lambda request: (FakeGoogle.refuse(fake, "nope") if request.url.path.endswith("/playlists") else original(request))
    report = await run(migrated, fake)
    assert report.ok and "nope" in report.skipped["playlists"]


async def test_the_shows_page_labels_videos_by_hashtag_and_playlist(site):  # noqa: F811
    client, s, engine, _ = site
    await login(client)
    async with engine.begin() as conn:
        items = {r.external_id: r.id for r in await conn.execute(text("SELECT id, external_id FROM content_item WHERE external_id LIKE 'v%'"))}
        await conn.execute(text("INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) "
                                "VALUES (:i, 'description', 'On the line #PraxisRun', 'h1', NOW())"), {"i": items["vShort1"]})
        account = (await conn.execute(text("SELECT account_id FROM content_item WHERE id = :i"), {"i": items["vLong1"]})).scalar()
        await conn.execute(text("INSERT INTO youtube_playlist (id, account_id, title, item_count, updated_at) "
                                "VALUES ('PLclash', :a, 'Clash debates', 1, NOW())"), {"a": account})
        await conn.execute(text("INSERT INTO youtube_playlist_item VALUES ('PLclash', :i)"), {"i": items["vLong1"]})
    page = (await client.get("/shows")).text
    assert "Praxis Run" in page and "#praxisrun" in page and "Clash debates" in page  # seeded shows, a tag offered, the playlist
    praxis = await scalar_id(engine, "Praxis Run")
    clash = await scalar_id(engine, "Cypher Clash")
    r = await client.post(f"/shows/{praxis}", data={"name": "Praxis Run", "hashtag": "#PraxisRun"})
    assert r.status_code == 303
    r = await client.post(f"/shows/{clash}", data={"name": "Cypher Clash", "hashtag": "", "playlist": "PLclash"})
    assert r.status_code == 303
    listing = (await client.get("/videos?period=all")).text
    assert "· Praxis Run" in listing and "· Cypher Clash" in listing
    only = (await client.get(f"/videos?period=all&show={praxis}")).text
    assert "vShort1" in only and "vLong1" not in only
    compared = (await client.get("/shows?kind=short")).text
    assert "Shorts by show" in compared and "Praxis Run" in compared and "No show" in compared
    refused = await client.post("/shows", data={"name": "praxis run"})
    assert refused.status_code == 400 and "already a show called" in refused.text
    await client.post(f"/shows/{clash}/delete")
    assert await scalar_id(engine, "Cypher Clash") is None
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT show_id FROM youtube_playlist"))).scalar() is None  # the playlist stays


async def scalar_id(engine, name):
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT id FROM youtube_show WHERE name = :n"), {"n": name})).scalar()


@pytest.mark.parametrize("path", ["/shows", "/shows?kind=short&period=365", "/shows?edit=1", "/titles?kind=short"])
async def test_the_show_pages_render(site, path):  # noqa: F811
    client, *_ = site
    await login(client)
    r = await client.get(path)
    assert r.status_code == 200 and "Traceback" not in r.text
