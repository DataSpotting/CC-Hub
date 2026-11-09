"""Text analysis for the post pages: sentiment, words, and post features.

Moved here from the posting app (``services/post_insights.py``) with the analysis pages. Changed
here since (2026-11-05): a group needs 10 posts, the day is four 6-hour bands, and the quote's
author, the card's layout and the link are features too.

Pure functions over text and numbers -- nothing here touches the database, so
everything is testable with a list of posts. Sentiment is VADER, which is
built for short social text and is a lexicon, not a model: scoring a few
thousand posts per request costs milliseconds and nothing is stored.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache

from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

from . import emotions

#: VADER's own cut-offs for "positive" and "negative" on the compound score.
POSITIVE_AT = 0.05
NEGATIVE_AT = -0.05

#: A group of posts smaller than this is shown greyed but never ranked or quoted as a
#: reason (the operator's rule: a handful of lucky posts is not a pattern).
MIN_GROUP = 10
#: A feature must beat the average by this factor to be offered as a reason.
MIN_LIFT = 1.15

HASHTAG = re.compile(r"#\w+")
_URL = re.compile(r"https?://\S+|www\.\S+")
_MENTION = re.compile(r"@\w+")
_WORD = re.compile(r"[^\W\d_][\w'\u2019-]*", re.UNICODE)

STOPWORDS = frozenset(
    """a about above after again all also am an and any are aren't as at be because been before being
    below between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down
    during each few for from further get got had hadn't has hasn't have haven't having he her here hers
    herself him himself his how i i'd i'll i'm i've if in into is isn't it it's its itself just let's like
    me more most my myself no nor not now of off on once only or other our ours ourselves out over own same
    she should shouldn't so some such than that that's the their theirs them themselves then there these they
    this those through to too under until up us very was wasn't we were weren't what when where which while
    who whom why will with won't would wouldn't you your yours yourself yourselves one also will via amp
    every always never even still way make made much many""".split()
)


@lru_cache(maxsize=1)
def _analyzer() -> SentimentIntensityAnalyzer:
    return SentimentIntensityAnalyzer()


def clean(text: str | None) -> str:
    """The words of a post: no links, no @names, hashtags kept as words."""
    text = _URL.sub(" ", text or "")
    return _MENTION.sub(" ", text)


def sentiment(text: str | None) -> float:
    """VADER's compound score, -1 (negative) to 1 (positive)."""
    cleaned = clean(text).strip()
    if not cleaned:
        return 0.0
    return float(_analyzer().polarity_scores(cleaned)["compound"])


def sentiment_label(score: float) -> str:
    if score >= POSITIVE_AT:
        return "positive"
    if score <= NEGATIVE_AT:
        return "negative"
    return "neutral"


def hashtags(text: str | None) -> list[str]:
    return [t.lower() for t in HASHTAG.findall(text or "")]


def words(text: str | None) -> list[str]:
    """Lower-cased content words: stop words, short words and hashtags gone."""
    without_tags = HASHTAG.sub(" ", clean(text))
    out = []
    for match in _WORD.findall(without_tags):
        word = match.lower().strip("'\u2019-")
        if len(word) >= 3 and word not in STOPWORDS:
            out.append(word)
    return out


# --- Features -----------------------------------------------------------------------

LENGTH_BUCKETS = ((100, "under 100 characters"), (200, "100-199 characters"), (280, "200-279 characters"))
LENGTH_LAST = "280 characters or more"
#: Four 6-hour quarters of the local day; the hours not listed (midnight to 6 am) are "night".
TIME_BANDS = ((6, 12, "morning"), (12, 18, "afternoon"), (18, 24, "evening"))
BAND_ORDER = ("morning", "afternoon", "evening", "night")
BAND_HOURS = {"morning": "6 am – noon", "afternoon": "noon – 6 pm", "evening": "6 pm – midnight", "night": "midnight – 6 am"}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

#: Feature key -> the sentence that explains it, with {group} and {lift}.
FEATURE_TITLES = {
    "format": "Format",
    "author_field": "Subject",
    "has_image": "Photo",
    "hashtags": "Hashtags",
    "length": "Length",
    "time_band": "Time of day",
    "weekday": "Day of week",
    "sentiment": "Tone",
    "emotion": "Emotion",
    "author": "Quote author",
    "card": "Card layout",
    "link": "Link",
    # From the curator, for news posts only (its export, pulled into curator_post).
    "rating": "Your rating of the story",
    "outlet": "Outlet",
    "outlet_band": "Outlet's factual rating",
    "story_topic": "Story topic",
    "post_kind": "News post kind",
    "speed": "How soon after the story",
    "edited": "Wording",
}

#: The curator's kinds of news post, in words.
POST_KINDS = {"article": "the shared link", "summary": "a summary", "commentary": "commentary"}
#: Hours from a story to its post: (upper limit, label).
SPEED_BANDS = ((3, "within 3 hours of the story"), (12, "3–12 hours after the story"), (24, "12–24 hours after the story"))
SPEED_LAST = "over a day after the story"


def story_values(story: dict | None) -> dict[str, str]:
    """A news post's story, from the curator, as feature values; nothing for any other post. A field
    the curator does not know is left out, not filled with a guess."""
    if not story:
        return {}
    out = {"rating": f"you rated {story['interest']}" if story.get("interest") else "you had not rated"}
    if story.get("outlet"):
        out["outlet"] = story["outlet"]
    out["outlet_band"] = f"outlets rated {story['band']}" if story.get("band") else "unrated outlets"
    if story.get("topic"):
        out["story_topic"] = story["topic"]
    if story.get("kind") in POST_KINDS:
        out["post_kind"] = POST_KINDS[story["kind"]]
    hours = story.get("hours")
    if hours is not None and hours >= 0:
        out["speed"] = next((label for limit, label in SPEED_BANDS if hours < limit), SPEED_LAST)
    if story.get("edited") is not None:
        out["edited"] = "in your own words" if story["edited"] else "in the model's words"
    return out


#: The posting app's card layouts, in words.
CARD_NAMES = {"split_left": "photo on the left", "split_right": "photo on the right", "split_top": "photo on top",
              "split_bottom": "photo below", "overlay": "photo behind the words", "whole": "whole photo",
              "split": "photo on the left"}


def length_bucket(chars: int) -> str:
    for limit, label in LENGTH_BUCKETS:
        if chars < limit:
            return label
    return LENGTH_LAST


def time_band(hour: int) -> str:
    for start, end, label in TIME_BANDS:
        if start <= hour < end:
            return label
    return "night"


def hashtag_bucket(count: int) -> str:
    if count == 0:
        return "no hashtags"
    if count <= 2:
        return "1-2 hashtags"
    return "3 or more hashtags"


@dataclass(slots=True)
class Features:
    """What can be said about a post before its numbers are known."""

    values: dict[str, str]
    sentiment: float
    #: The dominant emotion (``emotions.NEUTRAL`` when none stands out or the
    #: read is off) and every emotion's strength, strongest first.
    emotion: str = emotions.NEUTRAL
    feelings: dict[str, float] = field(default_factory=dict)
    #: The words that earned each emotion, biggest first: why a post got its label.
    triggers: dict[str, list[str]] = field(default_factory=dict)

    @property
    def sentiment_label(self) -> str:
        return sentiment_label(self.sentiment)


def features_of(
    *,
    text: str | None,
    format_label: str | None,
    author_field: str | None,
    image_count: int | None,
    hour: int,
    weekday: int,
    uses_hashtags: bool = True,
    author_name: str | None = None,
    card_layout: str | None = None,
    link: str | None = None,
    story: dict | None = None,
) -> Features:
    """``uses_hashtags`` False for a platform where hashtags are not how a post is tagged (Threads
    has one topic per post): "no hashtags" would then be a finding about nothing."""
    score = sentiment(text)
    values = {
        "length": length_bucket(len(text or "")),
        "has_image": "with a photo" if (image_count or 0) > 0 else "text only",
        "time_band": time_band(hour),
        "weekday": WEEKDAYS[weekday],
        "sentiment": sentiment_label(score),
    }
    if uses_hashtags:
        values["hashtags"] = hashtag_bucket(len(hashtags(text)))
    if format_label:
        values["format"] = format_label
    if author_field:
        values["author_field"] = author_field
    if author_name:
        values["author"] = author_name
    if card_layout:
        values["card"] = CARD_NAMES.get(card_layout, card_layout.replace("_", " "))
    if link:
        values["link"] = link
    values.update(story_values(story))
    feelings, triggers = emotions.analyse(clean(text))
    emotion = emotions.dominant(feelings)
    if emotions.available():
        values["emotion"] = emotion
    return Features(values=values, sentiment=score, emotion=emotion, feelings=feelings, triggers=triggers)


# --- Groups, lift and reasons --------------------------------------------------------


@dataclass(slots=True)
class Group:
    feature: str
    label: str
    n: int
    mean: float
    lift: float

    @property
    def thin(self) -> bool:
        return self.n < MIN_GROUP

    def as_dict(self) -> dict:
        return {
            "feature": self.feature, "label": self.label, "n": self.n,
            "mean": round(self.mean, 2), "lift": round(self.lift, 2), "thin": self.thin,
        }


def groups(items: Iterable[tuple[Features, float]]) -> dict[str, list[Group]]:
    """Per feature, each value's average score and its lift over everyone.

    ``items`` pairs a post's features with its score (interactions against its
    platform's usual). Lift 1.0 is average, 2.0 is twice as good.
    """
    items = list(items)
    if not items:
        return {}
    overall = sum(score for _, score in items) / len(items)
    buckets: dict[str, dict[str, list[float]]] = {}
    for feats, score in items:
        for feature, value in feats.values.items():
            buckets.setdefault(feature, {}).setdefault(value, []).append(score)
    out: dict[str, list[Group]] = {}
    for feature, by_value in buckets.items():
        rows = [
            Group(feature, value, len(scores), sum(scores) / len(scores),
                  (sum(scores) / len(scores)) / overall if overall > 0 else 0.0)
            for value, scores in by_value.items()
        ]
        # Ranked groups first, thin ones after; ties by label so the order is stable.
        rows.sort(key=lambda g: (g.thin, -g.lift, g.label))
        out[feature] = rows
    return out


def _sentence(feature: str, group: Group) -> str:
    gain = f"{group.lift:.1f}x your average" if group.lift >= 2 else f"{round((group.lift - 1) * 100)}% above your average"
    label = group.label
    if feature == "format":
        return f"{label} posts do well for you ({gain}, {group.n} posts)"
    if feature == "author_field":
        return f"Quotes about {label} do well for you ({gain}, {group.n} posts)"
    if feature == "has_image":
        return f"Posts {label} do well for you ({gain}, {group.n} posts)"
    if feature == "hashtags":
        return f"Posts with {label} do well for you ({gain}, {group.n} posts)" if label != "no hashtags" else f"Posts with no hashtags do well for you ({gain}, {group.n} posts)"
    if feature == "length":
        return f"Posts of {label} do well for you ({gain}, {group.n} posts)"
    if feature == "time_band":
        return f"Posting in the {label} works for you ({gain}, {group.n} posts)"
    if feature == "weekday":
        return f"{label} is a strong day ({gain}, {group.n} posts)"
    if feature == "emotion":
        return f"Posts that read as {emotions.ADJECTIVES.get(label, label)} do well for you ({gain}, {group.n} posts)"
    if feature == "author":
        return f"Quotes by {label} do well for you ({gain}, {group.n} posts)"
    if feature == "card":
        return f"Cards with the {label} do well for you ({gain}, {group.n} posts)"
    if feature == "link":
        return f"Posts with {label} do well for you ({gain}, {group.n} posts)"
    if feature == "rating":
        return f"Stories {label} do well for you ({gain}, {group.n} posts)"
    if feature in ("outlet", "outlet_band"):
        return f"Stories from {label} do well for you ({gain}, {group.n} posts)"
    if feature == "story_topic":
        return f"Stories about {label} do well for you ({gain}, {group.n} posts)"
    if feature == "post_kind":
        return f"Posting {label} does well for you ({gain}, {group.n} posts)"
    if feature == "speed":
        return f"Posting {label} works for you ({gain}, {group.n} posts)"
    if feature == "edited":
        return f"News posts {label} do well for you ({gain}, {group.n} posts)"
    return f"A {label} tone does well for you ({gain}, {group.n} posts)"


def reasons(feats: Features, table: dict[str, list[Group]], *, limit: int = 3) -> list[str]:
    """Up to ``limit`` reasons a post did well, each with its numbers.

    A reason is a feature of this post whose group beats the average by
    ``MIN_LIFT`` over at least ``MIN_GROUP`` posts -- so every one is backed by
    more than this single post. Fewer than ``limit`` come back when fewer
    qualify; nothing is invented to fill the list.
    """
    found: list[tuple[float, str, str]] = []
    for feature, value in feats.values.items():
        if feature == "emotion" and value == emotions.NEUTRAL:
            continue    # "no clear emotion" is the absence of a reason
        for group in table.get(feature, ()):
            if group.label == value and not group.thin and group.lift >= MIN_LIFT:
                found.append((group.lift, feature, _sentence(feature, group)))
    found.sort(key=lambda r: (-r[0], r[1]))
    return [sentence for _, _, sentence in found[:limit]]


# --- Words ----------------------------------------------------------------------------


def word_cloud(posts: Iterable[tuple[str | None, float]], *, limit: int = 60) -> list[dict]:
    """The words the given posts share, as ``{word, count, sentiment}``.

    A word counts once per post. ``sentiment`` is the mean tone of the posts it
    appears in, so the page can colour it. Words in a single post are left out:
    they say nothing about what posts have in common (unless there is only one
    post).
    """
    posts = list(posts)
    counts: Counter[str] = Counter()
    tone: dict[str, list[float]] = {}
    for text, score in posts:
        for word in set(words(text)):
            counts[word] += 1
            tone.setdefault(word, []).append(score)
    floor = 2 if len(posts) > 1 else 1
    ranked = sorted(((w, c) for w, c in counts.items() if c >= floor), key=lambda wc: (-wc[1], wc[0]))
    return [
        {"word": w, "count": c, "sentiment": round(sum(tone[w]) / len(tone[w]), 2)}
        for w, c in ranked[:limit]
    ]


def top_hashtags(texts: Iterable[str | None], *, limit: int = 15) -> list[dict]:
    counts: Counter[str] = Counter()
    for text in texts:
        counts.update(set(hashtags(text)))
    return [{"tag": t, "count": c} for t, c in sorted(counts.items(), key=lambda tc: (-tc[1], tc[0]))[:limit]]


# --- Leaderboards ---------------------------------------------------------------------


@dataclass(slots=True)
class Entry:
    """One post as a leaderboard sees it: the labels it used, and how it did."""

    labels: list[str]
    post_id: int
    platform: str
    score: float | None
    interactions: int | None
    when: str


def leaderboard(entries: Iterable[Entry]) -> dict:
    """Rank hashtags (or Threads topics) by how their posts did.

    ``labels`` are compared case-insensitively and a label counts once per post
    however often it was typed. A label's number is its posts' average score
    (interactions against what is usual on their platform), and ``lift`` is that
    against the average of *all* the posts given, so 2.0 is twice as good as
    posting without caring. A label on fewer than ``MIN_GROUP`` posts is listed
    under ``thin`` and never ranked: two lucky posts are not a pattern.
    """
    entries = list(entries)
    scored = [e.score for e in entries if e.score is not None]
    overall = sum(scored) / len(scored) if scored else 0.0
    by_label: dict[str, dict] = {}
    for entry in entries:
        for label in dict.fromkeys(entry.labels):
            key = label.lower()
            slot = by_label.setdefault(key, {"label": label, "entries": []})
            slot["entries"].append(entry)
    ranked: list[dict] = []
    thin: list[dict] = []
    for slot in by_label.values():
        group = slot["entries"]
        scores = [e.score for e in group if e.score is not None]
        read = [e for e in group if e.interactions is not None]
        mean = sum(scores) / len(scores) if scores else None
        best = max((e for e in group if e.score is not None), key=lambda e: (e.score, e.post_id), default=None)
        row = {
            "label": slot["label"], "posts": len(group), "read": len(read),
            "score": round(mean, 2) if mean is not None else None,
            "lift": round(mean / overall, 2) if mean is not None and overall > 0 else None,
            "per_post": round(sum(e.interactions for e in read) / len(read), 1) if read else None,
            "best_id": best.post_id if best else None,
            "platforms": sorted({e.platform for e in group}),
            "last_used": max(e.when for e in group),
        }
        (thin if len(group) < MIN_GROUP or mean is None else ranked).append(row)
    ranked.sort(key=lambda r: (-r["score"], -r["posts"], r["label"].lower()))
    thin.sort(key=lambda r: (-r["posts"], r["label"].lower()))
    return {"ranked": ranked, "thin": thin, "average": round(overall, 2)}
