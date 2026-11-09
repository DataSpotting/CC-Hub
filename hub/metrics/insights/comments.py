"""What people say under the videos and posts: questions to answer, what gets talked about, tone,
words, and who comes back. Pure functions over the rows ``web.queries.comment_rows`` returns, so each
is testable with a list of dicts.

- **Others only.** The account's own comments (thread follow-ups, link comments, its answers) are kept
  in the database but never counted here; they only say whether a question was answered.
- **A question** is a comment that asks something: a "?" or a question word first. It is a list to
  work through, so it says whether the account has answered (an own reply under it).
- **Tone** uses the same word list as the Posts page (VADER), so it reads the same way.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from . import emotions, text

QUESTION_START = frozenset(("how", "why", "what", "who", "when", "where", "which", "is", "are", "can", "could", "do",
                            "does", "did", "will", "would", "should", "has", "have", "any", "anyone"))
SHOWN = 25
WORDS_SHOWN = 30
REGULARS_SHOWN = 15


_FIRST_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def is_question(body: str | None) -> bool:
    plain = text.clean(body)
    if "?" in plain:
        return True
    first = _FIRST_WORD.search(plain)  # not text.words: it drops "how", "why" as stop words
    return first is not None and first.group(0).lower() in QUESTION_START


def others(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if not r["own"]]


def answered(rows: list[dict[str, Any]]) -> set[tuple[int, str]]:
    """(item, comment id) of every comment the account has replied under."""
    return {(r["item_id"], r["parent"]) for r in rows if r["own"] and r["parent"]}


def questions(rows: list[dict[str, Any]], limit: int = SHOWN) -> list[dict[str, Any]]:
    """Others' questions, newest first, each marked answered or not."""
    done = answered(rows)
    found = [{**r, "answered": (r["item_id"], r["external_id"]) in done} for r in others(rows) if is_question(r["body"])]
    found.sort(key=lambda r: (r["answered"], -(r["published_at"].timestamp() if r["published_at"] else 0)))
    return found[:limit]


def talked_about(rows: list[dict[str, Any]], limit: int = SHOWN) -> list[dict[str, Any]]:
    """The videos and posts with the most comments from others, with how many people that was."""
    by: dict[int, dict[str, Any]] = {}
    for r in others(rows):
        entry = by.setdefault(r["item_id"], {"item_id": r["item_id"], "title": r["title"], "url": r["url"], "where": r["where"],
                                             "link": r["link"], "comments": 0, "people": set()})
        entry["comments"] += 1
        entry["people"].add(r["author"] or "")
    out = sorted(by.values(), key=lambda e: (-e["comments"], e["title"] or ""))[:limit]
    return [{**e, "people": len(e["people"])} for e in out]


def tone(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Others' comments by tone: counts and shares of positive, neutral and negative."""
    labels = Counter(text.sentiment_label(text.sentiment(r["body"])) for r in others(rows))
    total = sum(labels.values())
    return {"total": total, "counts": {k: labels.get(k, 0) for k in ("positive", "neutral", "negative")},
            "shares": {k: (labels.get(k, 0) / total * 100 if total else 0.0) for k in ("positive", "neutral", "negative")}}


def common_words(rows: list[dict[str, Any]], limit: int = WORDS_SHOWN) -> list[tuple[str, int]]:
    """The words others use most, each counted once per comment; the channel's own subject words
    (strike, union, vote...) are left out, as on the Posts page, so the list says something new."""
    counts = Counter(w for r in others(rows) for w in set(text.words(r["body"])) if w not in emotions.TOPIC_WORDS and len(w) > 2)
    return counts.most_common(limit)


def regulars(rows: list[dict[str, Any]], limit: int = REGULARS_SHOWN) -> list[dict[str, Any]]:
    """The people who comment most, with on how many videos or posts and where."""
    by: dict[str, dict[str, Any]] = {}
    for r in others(rows):
        if not r["author"]:
            continue
        entry = by.setdefault(r["author"], {"author": r["author"], "comments": 0, "items": set(), "where": set()})
        entry["comments"] += 1
        entry["items"].add(r["item_id"])
        entry["where"].add(r["where"])
    out = sorted(by.values(), key=lambda e: (-e["comments"], e["author"].lower()))[:limit]
    return [{**e, "items": len(e["items"]), "where": sorted(e["where"])} for e in out]
