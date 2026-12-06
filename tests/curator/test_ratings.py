"""Outlet ratings: label mappings, the MBFC parser, storing, the import guard, matching.

Every record here is invented. The shape is MBFC's data-API file; the real
file stays in ``curator/data/`` and is never committed.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from hub.curator.models import OutletRating
from hub.curator.ratings import PROVIDERS
from hub.curator.ratings.aliases import AliasError, load_aliases
from hub.curator.ratings.match import match_report, ratings_for_source
from hub.curator.ratings.mbfc import parse_mbfc
from hub.curator.ratings.normalise import (
    band_for,
    domain_of,
    domain_suffixes,
    mbfc_lean_score,
    mbfc_reliability_score,
    name_key,
    outlet_domain,
)
from hub.curator.ratings.report import summarise
from hub.curator.ratings.run import ImportRefused, import_file
from hub.curator.ratings.store import upsert_rows
from tests.curator.conftest import NOW, make_article, make_source


def record(**overrides) -> dict:
    base = {
        "Source": "Example Gazette",
        "MBFC URL": "https://mediabiasfactcheck.com/example-gazette/",
        "Bias": "Left-Center",
        "Country": "USA",
        "Factual Reporting": "High",
        "Media Type": "Newspaper",
        "Source URL": "examplegazette.com",
        "Credibility": "High",
        "Source ID#": 1001,
        "Factual Score": 1.4,
        "Political Bias": "Left-Center",
        "": "",
    }
    base.update(overrides)
    return base


# --- Label mappings ----------------------------------------------------------


def test_lean_labels_map_onto_mbfcs_published_bands():
    labels = ("Extreme Left", "Left", "Left-Center", "Least Biased",
              "Right-Center", "Right", "Extreme Right")
    scores = [mbfc_lean_score(label) for label in labels]
    assert scores == [-0.9, -0.65, -0.35, 0.0, 0.35, 0.65, 0.9]
    assert scores == sorted(scores)


def test_far_left_and_far_right_sit_between_their_band_and_the_extreme():
    assert mbfc_lean_score("Extreme Left") < mbfc_lean_score("Far Left") < mbfc_lean_score("Left")
    assert mbfc_lean_score("Far Right") == -mbfc_lean_score("Far Left")


EN_DASH = chr(0x2013)  # spelled out: a literal one trips the ambiguous-character lint


@pytest.mark.parametrize("label", [f"Left{EN_DASH}Center", "  left-center ", "LEFT-CENTER"])
def test_lean_label_spelling_does_not_matter(label):
    assert mbfc_lean_score(label) == -0.35


def test_reliability_labels_rank_from_best_to_worst():
    order = ["Very High", "High", "Mostly Factual", "Mixed", "Low", "Very Low"]
    scores = [mbfc_reliability_score(label) for label in order]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] == 1.0 and 0.0 < scores[-1] < 0.1


@pytest.mark.parametrize("number, label", [
    (0, "very high"), (0.1, "high"), (1.9, "high"), (1.95, "high"), (2.0, "mostly factual"),
    (4.4, "mostly factual"), (4.45, "mostly factual"), (4.5, "mixed"), (6.4, "mixed"),
    (6.5, "low"), (8.4, "low"), (8.5, "very low"), (10, "very low"),
    (-3, "very high"), (14, "very low"),
])
def test_a_number_falls_in_mbfcs_published_band(number, label):
    assert band_for(number) == label


def test_a_label_alone_scores_the_middle_of_its_band():
    assert mbfc_reliability_score("Very High") == 1.0
    assert mbfc_reliability_score("High") == 0.9
    assert mbfc_reliability_score("Mixed") == 0.455
    assert mbfc_reliability_score("Very Low") == 0.075


def test_the_number_beats_the_label_and_zero_is_best():
    assert mbfc_reliability_score("High", 6.1) == 0.39
    assert mbfc_reliability_score(None, 0) == 1.0
    assert mbfc_reliability_score(None, 10) == 0.0
    assert mbfc_reliability_score("Low", 5.5) > mbfc_reliability_score("Low", 8.0)


def test_a_number_off_the_scale_is_clamped():
    assert mbfc_reliability_score(None, -4) == 1.0
    assert mbfc_reliability_score(None, 25) == 0.0


@pytest.mark.parametrize("label", [None, "", "  ", "Questionable", "Sideways", "N/A"])
def test_an_unknown_or_blank_label_is_none_never_a_guess(label):
    assert mbfc_lean_score(label) is None
    assert mbfc_reliability_score(label) is None


def test_domain_of_accepts_bare_domains_and_urls():
    assert domain_of("canarymission.org") == "canarymission.org"
    assert domain_of("https://www.Example.com/a/b?c=d") == "example.com"
    assert domain_of("http://feeds.npr.org:8080/rss.xml") == "feeds.npr.org"
    assert domain_of("localhost") is None
    assert domain_of("") is None and domain_of(None) is None and domain_of(5) is None


def test_domain_suffixes_offer_parents_but_not_a_bare_tld():
    assert domain_suffixes("feeds.npr.org") == ["feeds.npr.org", "npr.org"]
    assert domain_suffixes("npr.org") == ["npr.org"]
    assert domain_suffixes(None) == []


def test_name_key_ignores_case_accents_punctuation_and_a_leading_the():
    assert name_key("The New York Times") == name_key("new york times")
    assert name_key("Café & Co.") == name_key("cafe and co")
    assert name_key("NPR World") != name_key("NPR")


# --- The MBFC parser ---------------------------------------------------------


def test_a_record_becomes_a_row_and_the_junk_key_is_ignored():
    result = parse_mbfc([record()])
    (row,) = result.rows
    assert row.provider == "mbfc" and row.provider_id == "1001"
    assert row.outlet_name == "Example Gazette"
    assert row.domain == "examplegazette.com"
    assert (row.category, row.lean, row.lean_score) == ("Left-Center", "Left-Center", -0.35)
    assert (row.reliability, row.reliability_score) == ("High", 0.86)
    assert row.raw_score == 1.4 and row.credibility == "High"
    assert row.country == "USA" and row.media_type == "Newspaper"
    assert result.seen == 1 and not result.skipped


def test_a_questionable_source_keeps_its_lean_apart_from_its_category():
    (row,) = parse_mbfc([record(Bias="Questionable", **{"Political Bias": "Right"})]).rows
    assert row.category == "Questionable"
    assert (row.lean, row.lean_score) == ("Right", 0.65)


def test_a_category_that_is_not_a_lean_leaves_the_lean_empty():
    (row,) = parse_mbfc([record(Bias="Satire", **{"Political Bias": ""})]).rows
    assert row.category == "Satire" and row.lean is None and row.lean_score is None


def test_a_blank_political_bias_falls_back_to_a_bias_that_is_a_lean():
    (row,) = parse_mbfc([record(Bias="Right-Center", **{"Political Bias": None})]).rows
    assert (row.lean, row.lean_score) == ("Right-Center", 0.35)


def test_an_unmapped_lean_is_stored_raw_without_a_score():
    (row,) = parse_mbfc([record(**{"Political Bias": "Sideways Left"})]).rows
    assert row.lean == "Sideways Left" and row.lean_score is None


def test_an_extreme_lean_is_mapped():
    (row,) = parse_mbfc([record(**{"Political Bias": "Extreme Left"})]).rows
    assert row.lean_score == -0.9


def test_a_label_the_number_contradicts_is_scored_from_the_number():
    # Beijing Review in the real file: labelled High, 6.1, which is Mixed.
    (row,) = parse_mbfc([record(**{"Factual Reporting": "High", "Factual Score": 6.1})]).rows
    assert row.reliability == "High" and row.raw_score == 6.1
    assert row.reliability_score == 0.39


def test_with_no_usable_number_the_label_is_used():
    for score in (None, "", "n/a", "nan", float("inf")):
        (row,) = parse_mbfc([record(**{"Factual Reporting": "Mixed", "Factual Score": score})]).rows
        assert row.raw_score is None
        assert row.reliability_score == 0.455


def test_a_number_as_text_is_read():
    (row,) = parse_mbfc([record(**{"Factual Score": " 2.5 "})]).rows
    assert row.raw_score == 2.5 and row.reliability_score == 0.75


def test_ids_may_arrive_as_int_float_or_digit_string():
    rows = parse_mbfc([record(**{"Source ID#": v}, Source=f"n{v}")
                       for v in (7, 8.0, "9", " 10 ")]).rows
    assert [r.provider_id for r in rows] == ["7", "8", "9", "10"]


def test_bad_records_are_counted_and_skipped_not_fatal():
    data = [
        record(),
        "not a dict",
        None,
        record(**{"Source ID#": None}, Source="No id"),
        record(**{"Source ID#": True}, Source="Bool id"),
        record(**{"Source ID#": "abc"}, Source="Text id"),
        record(Source="  ", **{"Source ID#": 55}),
        record(**{"Source ID#": 2002}, **{"Factual Score": "n/a"}, Source="Odd score"),
    ]
    result = parse_mbfc(data)
    assert [r.outlet_name for r in result.rows] == ["Example Gazette", "Odd score"]
    assert result.rows[1].raw_score is None
    assert result.seen == 8
    assert sum(result.skipped.values()) == 6


def test_a_repeated_id_keeps_the_later_record_and_is_counted():
    result = parse_mbfc([record(Source="Old name"), record(Source="New name")])
    assert [r.outlet_name for r in result.rows] == ["New name"]
    assert result.duplicates == 1


def test_a_url_with_no_domain_still_imports_the_outlet():
    (row,) = parse_mbfc([record(**{"Source URL": ""})]).rows
    assert row.domain is None


def test_a_wrapper_object_holding_one_list_is_accepted():
    assert len(parse_mbfc({"status": "ok", "data": [record()]}).rows) == 1


@pytest.mark.parametrize("data", [{"a": 1}, {"a": [], "b": []}, "text", 5, None])
def test_a_file_of_the_wrong_shape_is_refused(data):
    with pytest.raises(ValueError):
        parse_mbfc(data)


# --- The read-out ------------------------------------------------------------


def test_summary_flags_labels_nothing_maps_and_finds_the_numbers_direction():
    rows = parse_mbfc([
        record(**{"Source ID#": 1}, Source="a", **{"Factual Reporting": "Very High", "Factual Score": 0.5}),
        record(**{"Source ID#": 2}, Source="b", **{"Factual Reporting": "Very High", "Factual Score": 0.9}),
        record(**{"Source ID#": 3}, Source="c", **{"Factual Reporting": "Very Low", "Factual Score": 9.1}),
        record(**{"Source ID#": 4}, Source="d", **{"Factual Reporting": "Unheard Of", "Factual Score": None}),
        record(**{"Source ID#": 5}, Source="e", **{"Political Bias": "Sideways Right"}),
    ]).rows
    summary = summarise(rows)
    assert summary.rows == 5 and summary.with_domain == 5
    assert summary.unmapped_reliabilities == {"Unheard Of": 1}
    assert summary.unmapped_leans == {"Sideways Right": 1}
    assert summary.score_ranges["very high"] == (2, 0.5, 0.9)
    assert summary.direction.startswith("lower number = more reliable")


def test_summary_reports_the_opposite_direction_too():
    rows = parse_mbfc([
        record(**{"Source ID#": 1}, Source="a", **{"Factual Reporting": "High", "Factual Score": 9.0}),
        record(**{"Source ID#": 2}, Source="b", **{"Factual Reporting": "Low", "Factual Score": 2.0}),
    ]).rows
    assert summarise(rows).direction.startswith("higher number = more reliable")


def test_summary_of_nothing_does_not_pretend():
    assert summarise([]).direction == "not enough data to tell"


def _mismatch_rows():
    return parse_mbfc([
        record(**{"Source ID#": 1}, Source="Fine", **{"Factual Reporting": "High", "Factual Score": 1.2}),
        record(**{"Source ID#": 2}, Source="Beijing Review", **{"Factual Reporting": "High", "Factual Score": 6.1}),
        record(**{"Source ID#": 3}, Source="Edge", **{"Factual Reporting": "Mostly Factual", "Factual Score": 4.5}),
        record(**{"Source ID#": 4}, Source="Badly off", **{"Factual Reporting": "Low", "Factual Score": 9.8}),
        record(**{"Source ID#": 5}, Source="No number", **{"Factual Reporting": "Mixed", "Factual Score": None}),
        record(**{"Source ID#": 6}, Source="Odd label", **{"Factual Reporting": "Wibble", "Factual Score": 3.0}),
    ]).rows


def test_summary_finds_labels_that_disagree_with_their_number_worst_first():
    summary = summarise(_mismatch_rows())
    assert summary.band_pairs == {("high", "mixed"): 1, ("mostly factual", "mixed"): 1,
                                  ("low", "very low"): 1}
    # Furthest off first (two bands), then the one-band ones by name.
    assert [d[0] for d in summary.band_disagreements] == ["Beijing Review", "Badly off", "Edge"]
    assert summary.label_only == 1  # "No number"; an unknown label is flagged elsewhere


def test_a_file_where_every_label_fits_reports_none():
    rows = parse_mbfc([record(), record(**{"Source ID#": 2}, Source="B")]).rows
    assert not summarise(rows).band_pairs


# --- Storing -----------------------------------------------------------------


async def count_ratings(session) -> int:
    return await session.scalar(select(func.count()).select_from(OutletRating))


async def test_storing_twice_changes_nothing_the_second_time(session):
    rows = parse_mbfc([record(), record(**{"Source ID#": 1002}, Source="Other")]).rows
    first = await upsert_rows(session, rows, now=NOW)
    second = await upsert_rows(session, rows, now=NOW + timedelta(days=400))
    assert (first.added, first.updated, first.unchanged) == (2, 0, 0)
    assert (second.added, second.updated, second.unchanged) == (0, 0, 2)
    assert await count_ratings(session) == 2
    stored = await session.scalar(select(OutletRating).where(OutletRating.provider_id == "1001"))
    assert stored.retrieved_at == NOW  # still when it last *changed*



async def test_an_over_long_field_is_trimmed_to_fit_not_a_failed_import(session):
    # SQLite stored any length; PostgreSQL refuses what overflows a column.
    long = record(**{"Media Type": "Newspaper " * 20, "Country": "U" * 300})
    first = await upsert_rows(session, parse_mbfc([long]).rows, now=NOW)
    again = await upsert_rows(session, parse_mbfc([long]).rows, now=NOW + timedelta(days=400))
    assert (first.added, again.unchanged) == (1, 1)  # the trimmed value is what compares
    stored = await session.scalar(select(OutletRating))
    assert len(stored.media_type) == 60 and len(stored.country) == 120

async def test_a_changed_rating_is_updated_and_redated(session):
    await upsert_rows(session, parse_mbfc([record()]).rows, now=NOW)
    later = NOW + timedelta(days=365)
    changed = record(**{"Factual Reporting": "Mixed", "Factual Score": 5.0})
    result = await upsert_rows(session, parse_mbfc([changed]).rows, now=later)
    assert result.updated == 1
    stored = await session.scalar(select(OutletRating))
    assert (stored.reliability, stored.reliability_score) == ("Mixed", 0.5)
    assert stored.retrieved_at == later


async def test_an_outlet_missing_from_a_newer_file_is_kept(session):
    await upsert_rows(session, parse_mbfc([record(), record(**{"Source ID#": 2}, Source="B")]).rows, now=NOW)
    await upsert_rows(session, parse_mbfc([record()]).rows, now=NOW)
    assert await count_ratings(session) == 2


# --- Importing a file --------------------------------------------------------


def write_json(tmp_path, data, name="mbfc.json", encoding="utf-8"):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding=encoding)
    return path


async def test_import_stores_rows_and_remembers_when(session, tmp_path):
    path = write_json(tmp_path, [record()])
    report = await import_file(session, "mbfc", path, now=NOW)
    assert report.stored.added == 1
    assert await count_ratings(session) == 1


async def test_a_dry_run_reads_and_reports_but_writes_nothing(session, tmp_path):
    path = write_json(tmp_path, [record()])
    report = await import_file(session, "mbfc", path, dry_run=True, now=NOW)
    assert report.dry_run and report.stored is None and len(report.parsed.rows) == 1
    assert await count_ratings(session) == 0
    # ...and it did not start the once-a-year clock.
    again = await import_file(session, "mbfc", path, now=NOW)
    assert again.stored.added == 1


async def test_a_second_import_within_the_window_is_refused_without_force(session, tmp_path):
    path = write_json(tmp_path, [record()])
    await import_file(session, "mbfc", path, now=NOW)
    with pytest.raises(ImportRefused, match="--force"):
        await import_file(session, "mbfc", path, now=NOW + timedelta(days=299))
    forced = await import_file(session, "mbfc", path, force=True, now=NOW + timedelta(days=1))
    assert forced.stored.unchanged == 1


async def test_a_dry_run_is_never_held_back_by_the_guard(session, tmp_path):
    path = write_json(tmp_path, [record()])
    await import_file(session, "mbfc", path, now=NOW)
    report = await import_file(session, "mbfc", path, dry_run=True, now=NOW + timedelta(days=1))
    assert report.dry_run


async def test_after_the_window_an_import_runs_again(session, tmp_path):
    path = write_json(tmp_path, [record()])
    await import_file(session, "mbfc", path, now=NOW)
    report = await import_file(session, "mbfc", path, now=NOW + timedelta(days=301))
    assert report.stored is not None


async def test_a_file_with_a_byte_order_mark_reads(session, tmp_path):
    path = write_json(tmp_path, [record()], encoding="utf-8-sig")
    assert (await import_file(session, "mbfc", path, dry_run=True)).parsed.rows


@pytest.mark.parametrize("content, expect", [
    ("{not json", "not valid JSON"),
    ('{"a": 1}', "expected a JSON list"),
])
async def test_an_unreadable_file_is_refused_with_a_reason(session, tmp_path, content, expect):
    path = tmp_path / "bad.json"
    path.write_text(content)
    with pytest.raises(ImportRefused, match=expect):
        await import_file(session, "mbfc", path)
    assert await count_ratings(session) == 0


async def test_a_missing_file_is_refused(session, tmp_path):
    with pytest.raises(ImportRefused, match="Cannot read"):
        await import_file(session, "mbfc", tmp_path / "nope.json")


async def test_a_file_with_no_usable_records_stores_nothing_and_does_not_start_the_clock(session, tmp_path):
    path = write_json(tmp_path, ["junk", None])
    with pytest.raises(ImportRefused, match="no usable"):
        await import_file(session, "mbfc", path, now=NOW)
    good = write_json(tmp_path, [record()], name="good.json")
    assert (await import_file(session, "mbfc", good, now=NOW)).stored.added == 1


async def test_an_unknown_provider_is_refused(session, tmp_path):
    with pytest.raises(ImportRefused, match="Unknown provider"):
        await import_file(session, "nope", write_json(tmp_path, []))


def test_the_registry_knows_mbfc():
    assert "mbfc" in PROVIDERS


# --- Matching ratings to sources ---------------------------------------------


async def stored_ratings(session):
    await upsert_rows(session, parse_mbfc([
        record(),
        record(**{"Source ID#": 2}, Source="The Daily Example", **{"Source URL": "dailyexample.com"}),
        record(**{"Source ID#": 3}, Source="NPR", **{"Source URL": "npr.org"}),
        record(**{"Source ID#": 4}, Source="Roundup Weekly", **{"Source URL": "roundup.example"}),
    ]).rows, now=NOW)


async def test_a_feed_on_a_subdomain_matches_the_outlets_main_domain(session):
    await stored_ratings(session)
    source = await make_source(session, "NPR World",
                               config={"url": "https://feeds.npr.org/1004/rss.xml"})
    (match,) = await ratings_for_source(session, source)
    assert match.rating.outlet_name == "NPR" and match.how == "domain"


async def test_articles_point_the_way_when_the_feed_address_does_not(session):
    await stored_ratings(session)
    source = await make_source(session, "Some Feed", config={"url": "https://feeds.feedburner.com/x"})
    await make_article(session, source, "One", url="https://www.examplegazette.com/a")
    (match,) = await ratings_for_source(session, source)
    assert match.rating.outlet_name == "Example Gazette" and match.how == "domain"


async def test_google_news_links_say_nothing_about_the_outlet(session):
    await stored_ratings(session)
    source = await make_source(session, "The Daily Example", source_type="publisher", config={})
    await make_article(session, source, "One", url="https://news.google.com/rss/articles/abc")
    (match,) = await ratings_for_source(session, source)
    assert match.how == "name" and match.rating.outlet_name == "The Daily Example"


async def test_a_roundup_feed_is_not_outvoted_by_the_sites_it_links_to(session):
    await stored_ratings(session)
    source = await make_source(session, "Roundup", config={"url": "https://roundup.example/feed"})
    await make_article(session, source, "One", url="https://www.examplegazette.com/a")
    await make_article(session, source, "Two", url="https://npr.org/b")
    matches = await ratings_for_source(session, source)
    assert [m.rating.outlet_name for m in matches] == ["Roundup Weekly"]


async def test_attribution_is_used_for_the_name_match(session):
    await stored_ratings(session)
    source = await make_source(session, "NPR Economy", source_type="rss",
                               config={"url": "https://nowhere.invalid/x.xml"})
    source.attribution = "NPR"
    await session.commit()
    (match,) = await ratings_for_source(session, source)
    assert match.rating.outlet_name == "NPR" and match.how == "name"


async def test_a_near_name_is_not_a_match(session):
    await stored_ratings(session)
    source = await make_source(session, "NPR World", source_type="publisher", config={})
    assert await ratings_for_source(session, source) == []


async def test_the_report_splits_matched_from_unmatched_and_skips_search_sources(session):
    await stored_ratings(session)
    await make_source(session, "NPR", source_type="publisher", config={})
    await make_source(session, "Nobody Heard Of", source_type="publisher", config={})
    await make_source(session, "Google search", source_type="search", config={"query": "x"})
    await make_source(session, "Retired", source_type="publisher", config={}, is_active=False)
    report = await match_report(session)
    assert [s.name for s, _ in report.matched] == ["NPR"]
    assert [s.name for s in report.unmatched] == ["Nobody Heard Of"]


async def test_a_publisher_named_like_an_address_matches_that_domain(session):
    await upsert_rows(session, parse_mbfc([
        record(**{"Source ID#": 9}, Source="Agence France-Presse", **{"Source URL": "afp.com"}),
    ]).rows, now=NOW)
    source = await make_source(session, "AFP.com", source_type="publisher", config={})
    (match,) = await ratings_for_source(session, source)
    assert match.how == "domain" and match.rating.outlet_name == "Agence France-Presse"


async def test_a_name_with_spaces_is_not_read_as_an_address(session):
    await upsert_rows(session, parse_mbfc([
        record(**{"Source ID#": 9}, Source="Elsewhere", **{"Source URL": "wall.st"}),
    ]).rows, now=NOW)
    source = await make_source(session, "24/7 Wall St.", source_type="publisher", config={})
    assert await ratings_for_source(session, source) == []


async def test_the_report_counts_articles_and_lists_the_busiest_unrated_first(session):
    await stored_ratings(session)
    rated = await make_source(session, "NPR", source_type="publisher", config={})
    quiet = await make_source(session, "Quiet Gazette", source_type="publisher", config={})
    busy = await make_source(session, "Busy Gazette", source_type="publisher", config={})
    for i in range(2):
        await make_article(session, rated, f"npr {i}", url=f"https://news.google.com/rss/a{i}")
    await make_article(session, quiet, "quiet", url="https://news.google.com/rss/q")
    for i in range(3):
        await make_article(session, busy, f"busy {i}", url=f"https://news.google.com/rss/b{i}")
    report = await match_report(session)
    assert [s.name for s in report.unmatched] == ["Busy Gazette", "Quiet Gazette"]
    assert report.total_articles == 6 and report.rated_articles == 2


# --- Paths in MBFC addresses, and aliases -------------------------------------


@pytest.mark.parametrize("value, expected", [
    ("cbsnews.com/dfw", "cbsnews.com/dfw"),
    ("https://www.Madison.com/WSJ/", "madison.com/wsj"),
    ("pbs.org", "pbs.org"),
    ("https://pbs.org/", "pbs.org"),
    ("localhost", None),
    (None, None),
])
def test_an_outlet_address_keeps_its_path(value, expected):
    assert outlet_domain(value) == expected


async def test_a_station_on_a_big_sites_path_never_borrows_the_big_sites_rating(session):
    await upsert_rows(session, parse_mbfc([
        record(**{"Source ID#": 1}, Source="CBS News", **{"Source URL": "cbsnews.com"}),
        record(**{"Source ID#": 2}, Source="KTVT Dallas", **{"Source URL": "cbsnews.com/dfw"}),
    ]).rows, now=NOW)
    source = await make_source(session, "Feed", config={"url": "https://www.cbsnews.com/latest/rss"})
    matches = await ratings_for_source(session, source, {})
    assert [m.rating.outlet_name for m in matches] == ["CBS News"]


async def test_an_alias_joins_names_no_rule_could(session):
    await upsert_rows(session, parse_mbfc([
        record(**{"Source ID#": 1}, Source="Associated Press", **{"Source URL": "apnews.com"}),
        record(**{"Source ID#": 2}, Source="AP Fan Page", **{"Source URL": "apfans.example"}),
    ]).rows, now=NOW)
    source = await make_source(session, "AP News", source_type="publisher", config={})
    assert await ratings_for_source(session, source, {}) == []
    (match,) = await ratings_for_source(session, source, {name_key("AP News"): "apnews.com"})
    assert match.how == "alias" and match.rating.outlet_name == "Associated Press"


async def test_an_alias_to_a_sections_exact_address_reaches_it(session):
    await upsert_rows(session, parse_mbfc([
        record(**{"Source ID#": 2}, Source="KTVT Dallas", **{"Source URL": "cbsnews.com/dfw"}),
    ]).rows, now=NOW)
    source = await make_source(session, "CBS Texas", source_type="publisher", config={})
    (match,) = await ratings_for_source(session, source, {name_key("CBS Texas"): "cbsnews.com/dfw"})
    assert match.rating.outlet_name == "KTVT Dallas"


async def test_an_alias_to_an_outlet_that_is_not_stored_falls_through_to_the_other_rules(session):
    await stored_ratings(session)
    source = await make_source(session, "NPR", source_type="publisher", config={})
    (match,) = await ratings_for_source(session, source, {name_key("NPR"): "nowhere.example"})
    assert match.how == "name"


def test_the_shipped_aliases_load_and_point_at_addresses():
    aliases = load_aliases()
    assert aliases[name_key("AP News")] == "apnews.com"
    assert all("." in address for address in aliases.values())
    assert not any(key.startswith("note") for key in aliases)


def test_a_broken_alias_file_says_what_to_fix(tmp_path):
    bad = tmp_path / "a.json"
    bad.write_text("{nope")
    with pytest.raises(AliasError, match="not valid JSON"):
        load_aliases(bad)
    bad.write_text('{"PBS": ""}')
    with pytest.raises(AliasError, match="needs an address"):
        load_aliases(bad)
    bad.write_text("[1]")
    with pytest.raises(AliasError, match="JSON object"):
        load_aliases(bad)
    bad.write_text('{"_note": "x", "PBS": "pbs.org"}')
    assert load_aliases(bad) == {"pbs": "pbs.org"}
