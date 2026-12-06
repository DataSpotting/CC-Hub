"""Reading quotes out of Wikiquote's wikitext."""

from __future__ import annotations

import httpx
import pytest

from hub.posting.services import wikiquote
from hub.posting.services.wikiquote import ParsedQuote, parse_quotes, strip_markup

#: Shaped like a real author page: an intro, a quotes section with sourced
#: and unsourced bullets, a sub-section, and the sections that hold other
#: people's words.
PAGE = """
{{wikipedia}}
'''Someone Notable''' (1928-2014) was an American author and poet.

==Quotes==
* There is no greater agony than bearing an untold story inside you.
** ''I Know Why the Caged Bird Sings'' (1969)
* You may not control all the events that happen to you, but you can decide not to be reduced by them.
* Short
* We delight in the beauty of the [[butterfly]], but rarely admit the changes it has gone through.<ref>Some citation</ref>

===Letters to a Young Poet (1929)===
* Nothing worth doing is ever finished in the doing of it, and that is the whole point.

==Quotes about Someone Notable==
* She was the finest writer of her generation.
** Another Person

==External links==
* [https://example.com Some link]
"""


def texts(parsed):
    return [item.text for item in parsed]


# --- markup ---


def test_italics_and_bold_come_off():
    assert strip_markup("''emphasis'' and '''strength''' remain") == (
        "emphasis and strength remain"
    )


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ("A [[butterfly]] emerges", "A butterfly emerges"),
        ("A [[Lepidoptera|butterfly]] emerges", "A butterfly emerges"),
        ("See [https://example.com the page] here", "See the page here"),
        ("Trailing [https://example.com]", "Trailing"),
    ],
)
def test_links_reduce_to_their_words(markup, expected):
    assert strip_markup(markup) == expected


def test_references_and_comments_are_dropped():
    assert strip_markup("Words<ref>Book, p. 12</ref> more") == "Words more"
    assert strip_markup("Words<ref name=x/> more") == "Words more"
    assert strip_markup("Words<!-- a note --> more") == "Words more"


def test_nested_templates_do_not_leave_half_a_brace_behind():
    assert strip_markup("Words {{cite book|title={{em|X}}}} after") == "Words after"


def test_wrapping_quotation_marks_come_off():
    assert strip_markup('“A quote.”') == "A quote."


# --- parsing a page ---


def test_top_level_bullets_are_taken_as_quotes():
    found = texts(parse_quotes(PAGE))
    assert "There is no greater agony than bearing an untold story inside you." in found
    assert any(line.startswith("You may not control") for line in found)


def test_a_sub_bullet_becomes_the_source_not_another_quote():
    """Wikiquote puts the work a quote came from on a ** beneath it."""
    parsed = parse_quotes(PAGE)
    first = next(p for p in parsed if p.text.startswith("There is no greater"))
    assert first.source == "I Know Why the Caged Bird Sings (1969)"
    assert not any(p.text.startswith("I Know Why") for p in parsed)


def test_quotes_about_the_person_are_left_out():
    """The single thing most likely to attribute someone else's words to
    the author."""
    found = texts(parse_quotes(PAGE))
    assert not any("finest writer" in line for line in found)


def test_external_links_are_left_out():
    assert not any("Some link" in line for line in texts(parse_quotes(PAGE)))


def test_sub_sections_of_the_quotes_section_still_count():
    found = texts(parse_quotes(PAGE))
    assert any(line.startswith("Nothing worth doing") for line in found)


def test_fragments_too_short_to_be_a_quote_are_dropped():
    assert "Short" not in texts(parse_quotes(PAGE))


def test_an_essay_length_bullet_is_dropped():
    page = "==Quotes==\n* " + ("word " * 200)
    assert parse_quotes(page) == []


def test_a_page_with_no_quotes_section_yields_nothing():
    assert parse_quotes("'''Someone''' was a person.\n\n==External links==\n* x") == []


def test_a_source_is_not_stolen_by_the_following_quote():
    page = (
        "==Quotes==\n"
        "* The first thing worth saying, at some reasonable length.\n"
        "** ''First Book''\n"
        "* The second thing worth saying, at some reasonable length.\n"
    )
    parsed = parse_quotes(page)
    assert parsed[0].source == "First Book"
    assert parsed[1].source is None


# --- fetching ---


def mock_client(monkeypatch, handler):
    def fake_build_client():
        return httpx.AsyncClient(
            base_url="https://en.wikiquote.org",
            headers={"User-Agent": wikiquote.USER_AGENT},
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(wikiquote, "build_client", fake_build_client)


async def test_a_page_is_requested_and_parsed(monkeypatch):
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        seen["agent"] = request.headers.get("user-agent")
        return httpx.Response(200, json={"parse": {"wikitext": PAGE}})

    mock_client(monkeypatch, handler)
    async with wikiquote.build_client() as client:
        quotes = await wikiquote.fetch_author(client, "Someone Notable")

    assert seen["params"]["page"] == "Someone Notable"
    assert seen["params"]["prop"] == "wikitext"
    # Wikimedia asks that a client identify itself.
    assert "social-posting-dashboard" in seen["agent"]
    assert len(quotes) >= 3


async def test_a_missing_page_yields_nothing_rather_than_raising(monkeypatch):
    """A wrong page title in the author list must not end the run."""
    mock_client(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"error": {"code": "missingtitle", "info": "no such page"}}
        ),
    )
    async with wikiquote.build_client() as client:
        assert await wikiquote.fetch_author(client, "Nobody At All") == []


@pytest.mark.parametrize("status", [404, 429, 500])
async def test_an_http_failure_yields_nothing_rather_than_raising(monkeypatch, status):
    mock_client(monkeypatch, lambda request: httpx.Response(status, text="no"))
    async with wikiquote.build_client() as client:
        assert await wikiquote.fetch_author(client, "Someone") == []


async def test_a_network_failure_yields_nothing_rather_than_raising(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no route")

    mock_client(monkeypatch, handler)
    async with wikiquote.build_client() as client:
        assert await wikiquote.fetch_author(client, "Someone") == []


async def test_a_non_json_response_yields_nothing(monkeypatch):
    mock_client(monkeypatch, lambda request: httpx.Response(200, text="<html>"))
    async with wikiquote.build_client() as client:
        assert await wikiquote.fetch_author(client, "Someone") == []


# --- the curated list ---


def test_every_curated_author_has_a_field_the_database_accepts():
    from hub.posting.models import AUTHOR_FIELDS

    for title, field in wikiquote.AUTHORS:
        assert field in AUTHOR_FIELDS, f"{title} has unknown field {field!r}"


def test_the_curated_list_has_no_duplicate_pages():
    titles = [title for title, _ in wikiquote.AUTHORS]
    assert len(titles) == len(set(titles))


def test_the_curated_list_covers_the_areas_that_were_asked_for():
    fields = {field for _, field in wikiquote.AUTHORS}
    assert "Creative Craft" in fields
    assert "Self-Help" in fields


def test_parsed_quotes_are_comparable():
    """The importer dedupes on them, so value equality matters."""
    assert ParsedQuote("a", "b") == ParsedQuote("a", "b")


def test_looks_english_keeps_english_and_drops_other_languages():
    from hub.posting.services.wikiquote import looks_english

    assert looks_english("The only thing we have to fear is fear itself.")
    assert looks_english("Whatever the mind can conceive and believe, it can achieve.")
    assert not looks_english("Wer ein Warum zum Leben hat, erträgt fast jedes Wie.")
    assert not looks_english("Carpe diem, quam minimum credula postero.")
    assert not looks_english("Ce n'est pas parce que les choses sont difficiles que nous n'osons pas.")
    assert not looks_english("Человек, у которого есть зачем жить, вынесет любое как.")


def test_subsections_of_a_skipped_section_stay_skipped():
    """Other people's words about the author sat under subheadings, and the
    first subheading used to end the skip -- so a poem *about* Lincoln was
    filed as Lincoln's."""
    wikitext = "\n".join(
        [
            "== Sourced ==",
            "* The ballot is stronger than the bullet in every honest contest here.",
            "== Quotes about Lincoln ==",
            "=== Poems ===",
            "* No Caesar he whom we lament, a man without a precedent, sent to do his work.",
            "** Richard Henry Stoddard, The Man We Mourn Today",
            "==== 1865 ====",
            "* Now he belongs to the ages, said the man standing at the bedside there.",
            "== Disputed ==",
            "=== Attributed elsewhere ===",
            "* You can fool all of the people some of the time, or so it is said.",
            "== External links ==",
        ]
    )
    texts = [q.text for q in parse_quotes(wikitext)]
    assert texts == ["The ballot is stronger than the bullet in every honest contest here."]


def test_a_quotes_section_after_a_skipped_one_counts_again():
    wikitext = "\n".join(
        [
            "== Quotes about Lincoln ==",
            "=== Poems ===",
            "* Somebody else wrote this line about him, and it is not his own.",
            "== Speeches ==",
            "=== 1863 ===",
            "* Government of the people, by the people, for the people, shall not perish.",
        ]
    )
    texts = [q.text for q in parse_quotes(wikitext)]
    assert texts == [
        "Government of the people, by the people, for the people, shall not perish."
    ]
