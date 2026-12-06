"""The tones a summary can be written in: three styles and six emotions.

The operator picks one per summary, in the curator's drafts and in posting's "Summarise this
link". A tone is a label and one instruction to the model; the key is stored on the post (the
curator's ``PublishedPost.tone``, posting's ``options.summary_tone``, which a curator summary
arrives as), so the metrics part can say which tones do well. One list for both parts (it was
two copies kept in step by hand before the hub). Add a tone, never rename a key -- stored posts
carry it.

An emotion is the account's own voice. The facts and the outlet's credit stay as
the article has them, so "angry ... according to Reuters" never reads as Reuters
being angry.
"""

from __future__ import annotations

DEFAULT_TONE = "neutral"

STYLES: dict[str, tuple[str, str]] = {
    # key: (label shown, instruction to the model)
    "neutral": (
        "Neutral briefing",
        "Measured and even-handed: what happened, the context that explains it, and what it "
        "means or what comes next.",
    ),
    "bottom_line": (
        "Bottom line first",
        "Open with the single most important implication -- the bottom line -- then the facts "
        "that support it, then what to watch for.",
    ),
    "plain": (
        "Plain-spoken",
        "Everyday words and short sentences, as you would explain it to a neighbour, "
        "without jargon.",
    ),
}

EMOTIONS: dict[str, tuple[str, str]] = {
    "sad": ("Sad", "Let it carry sadness and sympathy for those affected, without melodrama."),
    "angry": ("Angry", "Let it carry anger at what happened -- sharp and direct, never abusive."),
    "happy": ("Happy", "Let it carry warmth and gladness at the news."),
    "hopeful": ("Hopeful", "Let it carry hope: what could go right from here."),
    "worried": ("Worried", "Let it carry concern about the risks and what could go wrong."),
    "surprised": ("Surprised", "Let it carry surprise at what is unexpected in the story."),
}

#: Said with every emotion: the feeling is the account's, the facts are the article's.
EMOTION_RULE = (
    "The feeling is this account's own voice, shown through word choice and emphasis. "
    "Keep every fact exactly as the article gives it, and keep the outlet's credit neutral: "
    "never suggest the outlet feels this way."
)

TONES: dict[str, tuple[str, str]] = {**STYLES, **EMOTIONS}

#: For a drop-down: the two groups, in order.
GROUPS: tuple[tuple[str, dict[str, tuple[str, str]]], ...] = (("Style", STYLES), ("Emotion", EMOTIONS))


def normalise(tone: str | None) -> str:
    """A known tone key; anything else is the default."""
    return tone if tone in TONES else DEFAULT_TONE


def label(tone: str | None) -> str | None:
    return TONES[tone][0] if tone in TONES else None


def instruction(tone: str | None) -> str:
    tone = normalise(tone)
    text = TONES[tone][1]
    return f"{text} {EMOTION_RULE}" if tone in EMOTIONS else text
