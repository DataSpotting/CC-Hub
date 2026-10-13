"""The emotional read: NRC words, a little grammar, and an honest "nothing stands out"."""

from __future__ import annotations

import pytest

from services import emotions as em
from services import post_insights as pi


@pytest.mark.parametrize("text, expected", [
    ("I feel so happy and joyful, what a delightful celebration", "joy"),
    ("She was heartbroken, grieving and lonely", "sadness"),
    ("terrified, panic and dread everywhere", "fear"),
    ("a sudden astonishing miracle, what a shock", "surprise"),
    ("honest loyal reliable and trustworthy", "trust"),
    ("disgusting vile rotten filth", "disgust"),
    ("eagerly awaiting the exciting future with hope", "anticipation"),
    ("rage and fury, hostile and violent", "anger"),
])
def test_clear_text_reads_as_its_emotion(text, expected):
    scores = em.read(text)
    assert em.dominant(scores) == expected
    assert list(scores.values()) == sorted(scores.values(), reverse=True)     # strongest first


def test_text_with_no_emotion_words_is_neutral_not_forced_into_a_label():
    assert em.read("Buy now at the link") == {}
    assert em.dominant(em.read("Buy now at the link")) == em.NEUTRAL
    assert em.dominant({}) == em.NEUTRAL
    assert em.read("") == {} and em.read(None) == {}


def test_a_negated_word_counts_for_nothing():
    assert em.read("happy")["joy"] > 0
    assert em.read("not happy") == {}
    assert em.read("I am never really happy") == {}
    assert em.read("don\u2019t be happy") == {}                                 # a curly apostrophe is still a negation


def test_intensifiers_diminishers_capitals_and_exclamation_marks_change_the_strength():
    plain = em.read("happy")["joy"]
    assert em.read("very happy")["joy"] > plain
    assert em.read("slightly happy")["joy"] < plain
    assert em.read("HAPPY")["joy"] > plain
    assert em.read("happy!!!")["joy"] > plain
    assert em.read("happy!!!!!!")["joy"] == em.read("happy!!!")["joy"]           # the boost stops at three
    assert em.dominant(em.read("slightly happy")) == em.NEUTRAL                  # too faint to name


def test_an_inflected_word_finds_its_stem_and_the_result_is_deterministic():
    assert em.read("loved it")["joy"] > 0
    first = em.read("We were terrified, and then relieved and happy")
    assert first == em.read("We were terrified, and then relieved and happy")


def test_hostile_text_is_just_words():
    scores = em.read("<script>alert(1)</script> happy &amp; wonderful")
    assert em.dominant(scores) == "joy"
    assert all(isinstance(k, str) and isinstance(v, float) for k, v in scores.items())


def test_the_read_switches_itself_off_when_the_data_is_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(em, "DATA", tmp_path / "missing.json")
    em._load.cache_clear()
    try:
        assert em.available() is False
        assert em.read("happy") == {} and em.dominant(em.read("happy")) == em.NEUTRAL
        feats = pi.features_of(text="happy", format_label=None, author_field=None, image_count=0, hour=9, weekday=1)
        assert feats.emotion == em.NEUTRAL and "emotion" not in feats.values   # no emotion feature to rank on
    finally:
        monkeypatch.undo()
        em._load.cache_clear()
    assert em.available() is True


def test_an_unreadable_data_file_is_treated_like_a_missing_one(monkeypatch, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setattr(em, "DATA", bad)
    em._load.cache_clear()
    try:
        assert em.available() is False
    finally:
        monkeypatch.undo()
        em._load.cache_clear()


def test_links_and_at_names_are_not_read_as_feelings():
    feats = pi.features_of(text="https://happy.example/joyful @wonderful_user", format_label=None, author_field=None,
                           image_count=0, hour=9, weekday=1)
    assert feats.emotion == em.NEUTRAL and feats.feelings == {}


def test_emotion_is_a_feature_the_insights_can_rank_and_never_a_reason_when_neutral():
    def feats(label):
        return pi.Features(values={"emotion": label}, sentiment=0.0, emotion=label)

    joyful = [(feats("joy"), 3.0)] * 3
    plain = [(feats(em.NEUTRAL), 0.5)] * 6
    table = pi.groups(joyful + plain)
    (reason,) = pi.reasons(feats("joy"), table)
    assert reason.startswith("Posts that read as joyful do well for you") and "3 posts" in reason
    assert pi.reasons(feats(em.NEUTRAL), table) == []                              # "no clear emotion" is not a reason


def test_the_words_behind_a_label_are_listed_biggest_first_and_a_negated_word_is_not():
    scores, triggers = em.analyse("so happy and joyful, a delightful celebration! not sad")
    assert em.dominant(scores) == "joy"
    assert {"happy", "joyful", "delightful"} <= set(triggers["joy"])
    assert "sad" not in triggers.get("sadness", [])                    # "not sad" counts for nothing
    assert em.analyse("not happy") == ({}, {})
    assert em.analyse("Buy now at the link") == ({}, {})
    assert em.read("so happy and joyful") == em.analyse("so happy and joyful")[0]
    # Every listed word really is one of the emotion's own: no word explains a feeling it did not earn.
    lexicon, _ = em._load()
    for emotion, words in triggers.items():
        assert all(emotion in em._entry(w, lexicon) for w in words), emotion
    assert em.analyse("so happy and joyful") == em.analyse("so happy and joyful")      # deterministic
