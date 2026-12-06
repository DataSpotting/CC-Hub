"""Eras and breaks: the rules, the Eras page, and eras used on the other pages."""
from datetime import date, datetime

from sqlalchemy import text

from cypher_metrics import eras
from cypher_metrics.web.charts import compact
from cypher_metrics.eras import Era
from test_web import login, scalar, site  # noqa: F401  (site is a fixture)

D = date


def era(id, kind, start, end=None, name="x"):
    return Era(id, kind, name, start, end, "")


def test_eras_may_not_overlap_eras_but_a_break_may_sit_inside_one():
    existing = [era(1, "era", D(2021, 1, 1), D(2023, 6, 30), "Launch"), era(2, "era", D(2025, 9, 1), None, "Revival")]
    assert eras.problems("break", "Hiatus", D(2022, 1, 1), D(2022, 3, 1), "", existing) == []
    clash = eras.problems("era", "Middle", D(2023, 6, 30), D(2024, 1, 1), "", existing)
    assert len(clash) == 1 and "Launch" in clash[0]
    assert eras.problems("era", "Late", D(2030, 1, 1), None, "", existing)  # Revival is still going
    assert eras.problems("era", "Dormant", D(2023, 7, 1), D(2025, 8, 31), "", existing) == []  # fits exactly between
    assert eras.problems("era", "Launch", D(2021, 1, 1), D(2023, 7, 15), "", existing, editing=1) == []  # itself


def test_an_era_needs_a_name_a_start_and_an_end_after_its_start():
    assert len(eras.problems("era", " ", None, None, "", [])) == 2
    assert eras.problems("era", "A", D(2024, 5, 2), D(2024, 5, 1), "", []) == ["It ends before it starts."]
    assert eras.problems("phase", "A", D(2024, 5, 2), None, "", []) == ["Choose era or break."]
    assert eras.problems("era", "A" * 101, D(2024, 5, 2), None, "", [])


async def test_eras_are_added_compared_changed_and_deleted_on_the_page(site):  # noqa: F811
    client, s, engine, _ = site
    await login(client)
    r = await client.post("/eras", data={"kind": "era", "name": "Revival <b>2026</b>", "start": "2026-08-01", "end": ""})
    assert r.status_code == 303 and "Saved" in r.headers["location"]
    await client.post("/eras", data={"kind": "break", "name": "Hiatus", "start": "2026-09-10", "end": "2026-09-20"})
    page = (await client.get("/eras")).text
    assert "Revival &lt;b&gt;2026&lt;/b&gt;" in page and "<b>2026</b>" not in page
    views = await scalar(engine, "SELECT SUM(views) FROM item_snapshot WHERE basis='daily' AND reading_date >= '2026-08-01'")
    assert f"{views:,}" in page  # the era's views, up to the last reported day

    overlap = await client.post("/eras", data={"kind": "era", "name": "Clash", "start": "2026-10-01", "end": "2026-10-05"})
    assert overlap.status_code == 400 and "overlaps" in overlap.text and 'value="Clash"' in overlap.text  # typed values kept
    assert await scalar(engine, "SELECT COUNT(*) FROM era") == 2

    era_id = await scalar(engine, "SELECT id FROM era WHERE kind='era'")
    assert "Revival &lt;b&gt;2026&lt;/b&gt;" in (await client.get(f"/eras?edit={era_id}")).text
    await client.post(f"/eras/{era_id}", data={"kind": "era", "name": "Revival", "start": "2026-08-01", "end": "2026-10-15"})
    assert await scalar(engine, "SELECT end_date FROM era WHERE id = :i", i=era_id) == D(2026, 10, 15)
    await client.post(f"/eras/{era_id}/delete")
    assert await scalar(engine, "SELECT COUNT(*) FROM era") == 1


async def test_a_bad_date_is_refused_with_the_form_kept(site):  # noqa: F811
    client, *_ = site
    await login(client)
    r = await client.post("/eras", data={"kind": "era", "name": "Launch", "start": "July", "end": ""})
    assert r.status_code == 400 and "is not a date" in r.text and 'value="Launch"' in r.text


async def test_an_era_can_be_the_period_and_shows_on_the_chart(site):  # noqa: F811
    client, s, engine, _ = site
    await login(client)
    await client.post("/eras", data={"kind": "era", "name": "Revival", "start": "2026-08-01", "end": ""})
    await client.post("/eras", data={"kind": "break", "name": "Hiatus", "start": "2026-09-10", "end": "2026-09-20"})
    era_id = await scalar(engine, "SELECT id FROM era WHERE kind='era'")
    page = (await client.get(f"/?era={era_id}")).text
    assert "the era “Revival”, Aug 1, 2026 – Oct 30, 2026" in page
    assert "break-band" in page and "era-strip" in page and "Break: Hiatus" in page
    views = await scalar(engine, "SELECT SUM(views) FROM item_snapshot WHERE basis='daily' AND reading_date >= '2026-08-01'")
    assert f'<div class="value">{compact(views)}</div>' in page
    assert "vs the 91 days before" in page
    assert "“Revival”" in (await client.get(f"/videos?era={era_id}&sort=lifetime")).text
    # an unknown era falls back to the period; an era with no numbers says so
    assert (await client.get("/?era=999")).status_code == 200
    await client.post("/eras", data={"kind": "era", "name": "Long ago", "start": "2001-01-01", "end": "2001-12-31"})
    old = await scalar(engine, "SELECT id FROM era WHERE name='Long ago'")
    assert "No YouTube numbers fall inside" in (await client.get(f"/?era={old}")).text


async def test_static_files_are_linked_with_a_version_so_an_update_is_never_stale(site):  # noqa: F811
    client, *_ = site
    page = (await client.get("/login")).text
    assert "/static/app.css?v=" in page and "/static/charts.js?v=" in page


async def test_steps_left_running_by_a_killed_process_are_marked_interrupted(migrated):
    from cypher_metrics.db import make_engine
    from cypher_metrics.run import mark_interrupted

    engine = make_engine(migrated)
    try:
        async with engine.begin() as conn:
            source = (await conn.execute(text("SELECT id FROM source WHERE name='youtube'"))).scalar()
            await conn.execute(text("INSERT INTO reading_run (source_id, batch_key, started_at, status) VALUES "
                                    "(:s, 'daily:a', :t, 'running'), (:s, 'videos:a', :t, 'ok')"), {"s": source, "t": datetime(2026, 10, 31)})
        assert await mark_interrupted(engine) == 1
        assert await scalar(engine, "SELECT status FROM reading_run WHERE batch_key='daily:a'") == "interrupted"
        assert await scalar(engine, "SELECT status FROM reading_run WHERE batch_key='videos:a'") == "ok"
    finally:
        await engine.dispose()
