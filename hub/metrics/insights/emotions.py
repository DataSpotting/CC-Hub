"""An emotional read of a post, from the NRC word-emotion lexicon.

Moved here from the posting app (``services/emotions.py``) with the analysis pages, unchanged.

VADER says whether a post is positive or negative; this says *which feeling* it
carries: joy, trust, anticipation, surprise, sadness, fear, anger or disgust
(NRC's eight). It is a word list, not a model: a dictionary lookup per word, so
it costs next to nothing and can run on every page load. Nothing is
stored.

**What it can and cannot do.** It counts emotion words, with a little grammar
(negation, intensifiers, capitals, exclamation marks). It cannot hear sarcasm or
irony, it is weaker on short posts, and a post with no emotion words is
``neutral`` -- never forced into a label. Read it across many posts, as a lens on
patterns, not as a verdict on one.

**The data** (``insights/data/nrc_emotions.json``) is derived from the NRC
Emotion Lexicon, free for research and non-commercial use; see ``NRC-LICENSE.txt``
beside it. If the file is missing or unreadable the read switches itself off
(``available()`` is False) and nothing else is affected.

The functions take plain text: callers strip links and @names first
(``text.clean``).
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

DATA = Path(__file__).parent / "data" / "nrc_emotions.json"

EMOTIONS = ("joy", "trust", "anticipation", "surprise", "sadness", "fear", "anger", "disgust")
NEUTRAL = "neutral"

#: How each emotion is named in a sentence ("posts that read as joyful").
ADJECTIVES = {
    "joy": "joyful", "trust": "trusting", "anticipation": "hopeful", "surprise": "surprising",
    "sadness": "sad", "fear": "fearful", "anger": "angry", "disgust": "disgusted",
    NEUTRAL: "no clear emotion",
}

#: The channel's own subject words. NRC lists many of them under a feeling (strike, rail and picket
#: under anger, vote under six) because in everyday English they carry one, but here they are what
#: the posts are *about*, so a neutral news link reading "rail strike vote" came out angry. They are
#: left out of the read; the feeling words around them still count. Edit this list to suit the
#: subject; a word may be given in any form (strike covers striking, strikes).
TOPIC_WORDS = frozenset(
    """strike strikes striking striker strikers picket pickets picketing rail railway railroad union unions
    vote votes voting voted ballot labor labour board mill plant worker workers contract bargaining
    negotiate negotiation negotiations walkout lockout protest protests protesting rally rallies demand
    demands government police court judge law legal company management election president congress
    senate""".split()
)

#: The strongest emotion must reach this before a post is given one, or it is neutral.
MIN_STRENGTH = 0.25
#: A negation this close before a word cancels it ("not happy", "never really afraid").
NEGATION_WINDOW = 3

NEGATIONS = frozenset(
    """not no never none nobody nothing neither nor without cannot hardly barely
    cant dont doesnt didnt wont isnt arent wasnt werent shouldnt wouldnt couldnt aint""".split()
)
INTENSIFIERS = {
    "very": 1.5, "so": 1.3, "really": 1.4, "extremely": 1.7, "truly": 1.4, "deeply": 1.5,
    "incredibly": 1.6, "absolutely": 1.6, "utterly": 1.6, "totally": 1.4, "completely": 1.5,
}
DIMINISHERS = {"slightly": 0.5, "somewhat": 0.6, "kinda": 0.6, "bit": 0.6, "fairly": 0.8, "mildly": 0.5}

_WORD = re.compile(r"[^\W\d_][\w'\u2019]*", re.UNICODE)
#: Suffixes tried, in order, when a word is not in the lexicon itself.
_SUFFIXES = (("ing", ""), ("ing", "e"), ("ed", ""), ("ed", "e"), ("ies", "y"), ("es", ""), ("s", ""), ("ly", ""), ("ness", ""))


@lru_cache(maxsize=1)
def _load() -> tuple[dict[str, tuple[str, ...]], dict[str, float]] | None:
    """The word list and a weight per emotion, or None when the data is unusable."""
    try:
        raw = json.loads(DATA.read_text(encoding="utf-8"))
        words = {w: tuple(e for e in labels if e in EMOTIONS) for w, labels in raw.items()}
        words = {w: e for w, e in words.items() if e}
    except (OSError, ValueError, AttributeError, TypeError):
        logger.warning("The emotion lexicon %s could not be read; the emotional read is off", DATA)
        return None
    if not words:
        return None
    # Weights come from the whole lexicon, so leaving the subject words out does not shift them.
    counts = {e: sum(1 for labels in words.values() if e in labels) or 1 for e in EMOTIONS}
    words = {w: e for w, e in words.items() if w not in TOPIC_WORDS}
    mean = sum(counts.values()) / len(counts)
    # A word listed under several feelings spreads its weight over them, and the
    # rarer feelings count for a little more, so "happy" (joy, trust, anticipation
    # all at once) does not tie every time and fall to whichever is listed first.
    weights = {e: (mean / counts[e]) ** 0.5 for e in EMOTIONS}
    return words, weights


def _norm(token: str) -> str:
    """Lower-cased, with apostrophes dropped so "don't" and "dont" are one word."""
    return token.lower().replace("\u2019", "").replace("'", "")


def available() -> bool:
    return _load() is not None


def _entry(word: str, words: dict[str, tuple[str, ...]]) -> tuple[str, ...] | None:
    if word in words:
        return words[word]
    for suffix, replacement in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            stem = word[: -len(suffix)] + replacement
            if stem in words:
                return words[stem]
    return None


def analyse(text: str | None) -> tuple[dict[str, float], dict[str, list[str]]]:
    """Each emotion's strength in ``text``, and the words that earned it.

    Strengths (only those above zero) come back strongest first. The words are
    the ones that counted toward each emotion, as typed and lower-cased, the
    biggest contributor first, so a page can say *why* a post got its label. A
    negated word counts for nothing and so is never listed; an intensifier or
    diminisher just before a word scales it; a word in capitals counts a little
    more, and each "!" (up to three) lifts the whole read a little. Both are
    empty when the read is off or nothing in the text carries a feeling.
    """
    loaded = _load()
    if loaded is None or not text:
        return {}, {}
    words, weights = loaded
    tokens = _WORD.findall(text)
    scores: dict[str, float] = {}
    earned: dict[str, dict[str, float]] = {}
    for index, token in enumerate(tokens):
        lowered = _norm(token)
        labels = _entry(lowered, words)
        if not labels:
            continue
        before = [_norm(t) for t in tokens[max(0, index - NEGATION_WINDOW):index]]
        if any(t in NEGATIONS for t in before):
            continue
        scale = 1.0
        if before:
            scale *= INTENSIFIERS.get(before[-1], DIMINISHERS.get(before[-1], 1.0))
        if token.isupper() and len(token) >= 3:
            scale *= 1.2
        share = scale / len(labels)
        for emotion in labels:
            amount = share * weights[emotion]
            scores[emotion] = scores.get(emotion, 0.0) + amount
            by_word = earned.setdefault(emotion, {})
            by_word[lowered] = by_word.get(lowered, 0.0) + amount
    if not scores:
        return {}, {}
    lift = 1 + 0.1 * min(text.count("!"), 3)
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], EMOTIONS.index(kv[0])))
    triggers = {
        emotion: [w for w, _ in sorted(earned[emotion].items(), key=lambda kv: (-kv[1], kv[0]))]
        for emotion, _ in ranked
    }
    return {emotion: round(strength * lift, 3) for emotion, strength in ranked}, triggers


def read(text: str | None) -> dict[str, float]:
    """Each emotion's strength in ``text``, strongest first (see ``analyse``)."""
    return analyse(text)[0]


def dominant(scores: dict[str, float]) -> str:
    """The strongest emotion, or ``neutral`` when none reaches ``MIN_STRENGTH``."""
    if not scores:
        return NEUTRAL
    emotion, strength = next(iter(scores.items()))
    return emotion if strength >= MIN_STRENGTH else NEUTRAL
