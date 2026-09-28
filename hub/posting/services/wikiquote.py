"""Reading quotes off Wikiquote.

Wikiquote has a real API, is CC BY-SA, and explicitly permits automated
access given a descriptive User-Agent — which makes it the renewable source
this app needed. The attribution the cards already carry satisfies the
licence for short quotations.

Wikitext is not a data format, though, so the parsing here is deliberately
timid: it takes only what it is confident about and drops the rest. A page
that yields nothing is a page to look at by hand, not a bug to work around.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

API_URL = "https://en.wikiquote.org/w/api.php"

#: Wikimedia asks for a descriptive agent that identifies the tool.
USER_AGENT = (
    "social-posting-dashboard/0.1 "
    "(https://github.com/DataSpotting/CC-SocialPosting)"
)

#: One request a second. Well inside what Wikimedia asks of API clients, and
#: this is a job that runs once.
REQUEST_INTERVAL = 1.0
TIMEOUT = httpx.Timeout(30.0, connect=10.0)

#: Shorter than this and it is a fragment or a heading that slipped through;
#: longer and it is an essay excerpt no platform will take.
MIN_CHARS = 25
MAX_CHARS = 600

#: Sections that hold other people's words, citations or navigation. Matched
#: against the heading text, anchored so a section like "About writing" is
#: kept while "About Maya Angelou" is not.
_SKIP_SECTION = re.compile(
    r"^\s*(quotes?\s+about|about\s+\w+\s+\w+|external\s+links?|see\s+also|"
    r"references?|further\s+reading|bibliography|notes?|sources?|"
    r"disputed|misattributed|attributed)\b",
    re.IGNORECASE,
)

_HEADING = re.compile(r"^(={2,6})\s*(.*?)\s*\1\s*$")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_REF_PAIR = re.compile(r"<ref[^>]*>.*?</ref>", re.DOTALL | re.IGNORECASE)
_REF_SELF = re.compile(r"<ref[^>]*/>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}", re.DOTALL)
_WIKILINK = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]")
_EXTLINK_LABELLED = re.compile(r"\[https?://\S+\s+([^\]]*)\]")
_EXTLINK_BARE = re.compile(r"\[https?://\S+\]")
_WHITESPACE = re.compile(r"\s+")


#: Common English function words. Wikiquote's English pages quote some people in
#: their original language (German, Latin, Greek) alongside or instead of the
#: translation, and the parser cannot tell a bullet's language from its markup.
_ENGLISH_WORDS = frozenset(
    "the of and to a in is that it you i he she we they was for on with as be "
    "are this not but have his her by at from or an my your our all what who "
    "will can if no so there their when which do one has had been were would "
    "more than them about into me us him its how any only out up "
    "without ever never nothing every each must should could very just like "
    "than then these those because while where why does did being".split()
)
_WORD = re.compile(r"[A-Za-z']+")
#: A quote needs this share of its words to be English function words. Real
#: English prose sits around 30-50%; German, French or Latin quotes rarely reach 5%.
_MIN_ENGLISH_RATIO = 0.12


def looks_english(text: str) -> bool:
    """Whether a quote reads as English, judged without a language library.

    Timid on purpose, like the rest of the parser: an occasional English quote
    thrown away costs nothing in a pool of thousands, a German one posted under
    an English author does.
    """
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    # Cyrillic, Greek, CJK, Arabic... Accented Latin (a naive, "cafe") is left
    # to the word test rather than rejected here.
    if sum(c.isascii() for c in letters) / len(letters) < 0.9:
        return False
    words = [w.lower() for w in _WORD.findall(text)]
    if not words:
        return False
    hits = sum(w in _ENGLISH_WORDS for w in words)
    return hits / len(words) >= _MIN_ENGLISH_RATIO


@dataclass(frozen=True)
class ParsedQuote:
    text: str
    source: str | None = None


def strip_markup(text: str) -> str:
    """Turn a line of wikitext into plain prose."""
    text = _COMMENT.sub("", text)
    text = _REF_PAIR.sub("", text)
    text = _REF_SELF.sub("", text)

    # Templates nest, so collapse repeatedly until it settles rather than
    # leaving half a {{cite}} in the middle of a quote.
    for _ in range(5):
        collapsed = _TEMPLATE.sub("", text)
        if collapsed == text:
            break
        text = collapsed

    text = _WIKILINK.sub(r"\1", text)
    text = _EXTLINK_LABELLED.sub(r"\1", text)
    text = _EXTLINK_BARE.sub("", text)
    text = _TAG.sub("", text)
    text = text.replace("'''", "").replace("''", "")
    text = text.replace("&nbsp;", " ").replace("&mdash;", "—")
    text = _WHITESPACE.sub(" ", text).strip()
    return text.strip("“”\"").strip()


def parse_quotes(wikitext: str) -> list[ParsedQuote]:
    """Pull quotes out of an author page.

    Only top-level ``*`` bullets count. A ``**`` directly beneath one is
    Wikiquote's convention for where the quote came from, so it becomes the
    source rather than being mistaken for another quote.
    """
    found: list[ParsedQuote] = []
    #: Depth (number of "=") of the skipped section we are inside, or None.
    #: A skipped section runs until a heading at the same depth or shallower:
    #: its own subheadings ("=== Poems ===" under "== Quotes about Lincoln ==")
    #: are still other people's words, and used to switch skipping off.
    skip_depth: int | None = None

    for raw in wikitext.splitlines():
        line = raw.rstrip()

        heading = _HEADING.match(line)
        if heading:
            depth = len(heading.group(1))
            if skip_depth is not None and depth <= skip_depth:
                skip_depth = None
            if skip_depth is None and _SKIP_SECTION.match(heading.group(2)):
                skip_depth = depth
            continue

        if skip_depth is not None or not line.startswith("*"):
            continue

        # "**" and deeper: context for the bullet above it.
        if line.startswith("**"):
            if found and found[-1].source is None:
                source = strip_markup(line.lstrip("*").strip())
                if source and len(source) <= 300:
                    found[-1] = ParsedQuote(found[-1].text, source)
            continue

        text = strip_markup(line.lstrip("*").strip())
        if MIN_CHARS <= len(text) <= MAX_CHARS and looks_english(text):
            found.append(ParsedQuote(text))

    return found


def build_client() -> httpx.AsyncClient:
    """The one place a client is made, so tests can swap the transport."""
    return httpx.AsyncClient(
        base_url="https://en.wikiquote.org",
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT,
        follow_redirects=True,
    )


async def fetch_wikitext(client: httpx.AsyncClient, title: str) -> str | None:
    """The raw wikitext of one page, or None if there is nothing to read."""
    try:
        response = await client.get(
            "/w/api.php",
            params={
                "action": "parse",
                "page": title,
                "prop": "wikitext",
                "format": "json",
                "formatversion": "2",
                "redirects": "1",
            },
        )
    except httpx.RequestError as exc:
        logger.warning("Could not reach Wikiquote for %s: %s", title, exc)
        return None

    if response.status_code != 200:
        logger.warning("Wikiquote returned HTTP %s for %s", response.status_code, title)
        return None

    try:
        payload = response.json()
    except ValueError:
        logger.warning("Wikiquote sent something that is not JSON for %s", title)
        return None

    if "error" in payload:
        logger.warning(
            "Wikiquote has no page for %s (%s)",
            title,
            payload["error"].get("code", "unknown"),
        )
        return None

    return payload.get("parse", {}).get("wikitext")


async def fetch_author(client: httpx.AsyncClient, title: str) -> list[ParsedQuote]:
    wikitext = await fetch_wikitext(client, title)
    if not wikitext:
        return []
    return parse_quotes(wikitext)


#: The curated starting list: the authors already in use, plus the two areas
#: asked for -- people on making creative work, and self-help. Each entry is
#: the Wikiquote page title and the field to record against the author.
#: A page that does not exist is reported and skipped, so this list being
#: imperfect costs nothing.
AUTHORS: tuple[tuple[str, str], ...] = (
    # Philosophy
    ("Marcus Aurelius", "Philosophy"),
    ("Epictetus", "Philosophy"),
    ("Socrates", "Philosophy"),
    ("Immanuel Kant", "Philosophy"),
    ("John Stuart Mill", "Philosophy"),
    ("Jean-Jacques Rousseau", "Philosophy"),
    ("Peter Singer", "Philosophy"),
    ("John Rawls", "Philosophy"),
    ("Friedrich Nietzsche", "Philosophy"),
    ("Simone Weil", "Philosophy"),
    # Spirituality
    ("Laozi", "Spirituality"),
    ("Bhagavad Gita", "Spirituality"),
    ("Thich Nhat Hanh", "Spirituality"),
    ("Ralph Waldo Emerson", "Spirituality"),
    # Strategy
    ("Sun Tzu", "Strategy"),
    ("Robert Greene", "Strategy"),
    ("Niccolo Machiavelli", "Strategy"),
    # Civil Rights
    ("Martin Luther King Jr.", "Civil Rights"),
    ("Malcolm X", "Civil Rights"),
    ("Frederick Douglass", "Civil Rights"),
    ("W. E. B. Du Bois", "Civil Rights"),
    ("Angela Davis", "Civil Rights"),
    ("Bell hooks", "Civil Rights"),
    ("Marcus Garvey", "Civil Rights"),
    ("Desmond Tutu", "Civil Rights"),
    # Economics
    ("Adam Smith", "Economics"),
    ("Milton Friedman", "Economics"),
    ("Friedrich Hayek", "Economics"),
    ("John Maynard Keynes", "Economics"),
    ("Paul Krugman", "Economics"),
    ("Thomas Sowell", "Economics"),
    # Politics
    ("Thomas Paine", "Politics"),
    ("James Madison", "Politics"),
    ("Alexander Hamilton", "Politics"),
    ("Alexis de Tocqueville", "Politics"),
    ("Abraham Lincoln", "Politics"),
    # Psychology
    ("Carl Jung", "Psychology"),
    ("Daniel Kahneman", "Psychology"),
    ("Abraham Maslow", "Psychology"),
    ("Jonathan Haidt", "Psychology"),
    ("Carl Rogers", "Psychology"),
    # Literature
    ("Maya Angelou", "Literature"),
    ("James Baldwin", "Literature"),
    ("Toni Morrison", "Literature"),
    ("Oscar Wilde", "Literature"),
    ("Virginia Woolf", "Literature"),
    ("Kurt Vonnegut", "Literature"),
    ("Ursula K. Le Guin", "Literature"),
    ("Rainer Maria Rilke", "Poetry"),
    ("Mary Oliver", "Poetry"),
    ("Ocean Vuong", "Poetry"),
    # Creative Craft -- on the making of things
    ("Ray Bradbury", "Creative Craft"),
    ("Stephen King", "Creative Craft"),
    ("Anne Lamott", "Creative Craft"),
    ("Vincent van Gogh", "Creative Craft"),
    ("Pablo Picasso", "Creative Craft"),
    ("Leonardo da Vinci", "Creative Craft"),
    ("Georgia O'Keeffe", "Creative Craft"),
    ("Agnes Martin", "Creative Craft"),
    ("Robert Pirsig", "Creative Craft"),
    ("Twyla Tharp", "Creative Craft"),
    # Self-Help
    ("Dale Carnegie", "Self-Help"),
    ("Viktor Frankl", "Self-Help"),
    ("Napoleon Hill", "Self-Help"),
    ("Stephen Covey", "Self-Help"),
    ("Wayne Dyer", "Self-Help"),
    ("Zig Ziglar", "Self-Help"),
    ("Ryan Holiday", "Self-Help"),
    # Journalism, sociology, science, education, activism, business
    ("Christopher Hitchens", "Journalism"),
    ("Ida B. Wells", "Journalism"),
    ("Michael Eric Dyson", "Sociology"),
    ("Noam Chomsky", "Sociology"),
    ("Carl Sagan", "Science"),
    ("Richard Feynman", "Science"),
    ("Paulo Freire", "Education"),
    ("Maria Montessori", "Education"),
    ("Winona LaDuke", "Activism"),
    ("Rachel Carson", "Activism"),
    ("Peter Drucker", "Business"),
    ("W. Edwards Deming", "Business"),
)
