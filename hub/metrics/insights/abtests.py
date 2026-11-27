"""Lessons from the posting app's A/B tests: what tends to win when one thing is changed.

The posting app makes each test, compares its versions platform by platform (same checkpoint,
per 1,000 followers on each post's day) and keeps the verdict when the test closes; this app
pools those verdicts, as the operator decided analysis lives here. B is always the version
*with* the thing tested (the photo, the link, the new wording), so "B won" reads as "the change
won", and tests that changed the same thing can be counted together.

One test is an anecdote. Each platform's comparison is one result (a test on two platforms says
something twice), and a lesson is only called once there are ``MIN_RESULTS`` decided results
and a sign test says the split is unlikely by chance (``P_CALL``): with a few hundred followers
most single differences are noise. Excluded tests ("don't count this test") and tests still
running count for nothing. The typical change (``lift``) is the median of B's score over A's
minus one, on per-1k where both had follower counts and on raw interactions otherwise --
each result on the basis the posting app compared it on.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from math import comb
from statistics import median

#: The posting app's change kinds (its ``ab_tests.CHANGE_KINDS``): the keys are the contract.
CHANGE_KINDS: dict[str, str] = {
    "wording": "Wording",
    "photo": "Photo or no photo",
    "meme": "Meme or no meme",
    "link": "Link or no link",
    "link_placement": "Where the link goes",
    "hashtags": "Hashtags or none",
    "thread": "Thread or single post",
    "card_layout": "Card layout",
    "time": "Time of day",
    "other": "Something else",
}
#: Decided results (wins either way, ties left out) before anything is called; the Posts page's
#: rule (``text.MIN_GROUP``): nothing is called best on fewer than ten.
MIN_RESULTS = 10
#: A split this unlikely by chance (two-sided sign test) is called a lesson.
P_CALL = 0.05
#: "new wording: as a question (written by gemma3:12b)" -> "as a question"
_STYLE = re.compile(r"^new wording:\s*(.+?)\s*(?:\(written by [^)]*\))?\s*$", re.IGNORECASE)


@dataclass
class Version:
    label: str
    description: str | None
    waiting: int = 0
    posts: list[str] = field(default_factory=list)


@dataclass
class Score:
    label: str
    interactions: int | None
    followers: int | None
    per_1k: float | None
    views: int | None
    comments: int | None


@dataclass
class Result:
    platform: str
    checkpoint: int | None
    per_follower: bool
    winner: str | None
    margin_pct: int | None
    scores: list[Score] = field(default_factory=list)

    def score_of(self, label: str) -> float | None:
        s = next((s for s in self.scores if s.label == label), None)
        if s is None:
            return None
        value = s.per_1k if self.per_follower else s.interactions
        return float(value) if value is not None else None

    @property
    def lift(self) -> float | None:
        """B's score over A's, minus one: +0.4 is B 40% ahead. None without both, or with A at nothing."""
        a, b = self.score_of("A"), self.score_of("B")
        if a is None or b is None or a <= 0:
            return None
        return b / a - 1


@dataclass
class Test:
    id: int
    name: str
    change_kind: str
    expectation: str | None
    status: str
    excluded: bool
    excluded_reason: str | None
    source: str | None
    note: str | None
    created_at: object
    closed_at: object
    versions: list[Version] = field(default_factory=list)
    results: list[Result] = field(default_factory=list)

    @property
    def counted(self) -> bool:
        return self.status == "closed" and not self.excluded

    @property
    def kind_label(self) -> str:
        return CHANGE_KINDS.get(self.change_kind, self.change_kind)

    def version(self, label: str) -> Version | None:
        return next((v for v in self.versions if v.label == label), None)

    @property
    def style(self) -> str | None:
        """For a wording test, the kind of rewrite B was, from its description."""
        b = self.version("B")
        found = _STYLE.match((b.description or "") if b else "")
        return found.group(1).strip().lower() if found and self.change_kind == "wording" else None

    @property
    def platform_results(self) -> list[Result]:
        return [r for r in self.results if r.platform != "all"]

    @property
    def total(self) -> Result | None:
        return next((r for r in self.results if r.platform == "all"), None)


@dataclass
class Lesson:
    key: str
    label: str
    tests: int = 0
    b_wins: int = 0
    a_wins: int = 0
    ties: int = 0
    lifts: list[float] = field(default_factory=list)

    @property
    def decided(self) -> int:
        return self.b_wins + self.a_wins

    @property
    def p_value(self) -> float | None:
        return sign_test(self.b_wins, self.a_wins) if self.decided else None

    @property
    def lift(self) -> float | None:
        return median(self.lifts) if self.lifts else None

    @property
    def verdict(self) -> str:
        if self.decided < MIN_RESULTS:
            return "too_few"
        if self.p_value is not None and self.p_value <= P_CALL:
            return "change_wins" if self.b_wins > self.a_wins else "change_loses"
        return "no_difference"


def sign_test(wins: int, losses: int) -> float:
    """Two-sided p-value for a split this uneven or more, if each result were a coin toss."""
    n = wins + losses
    if n == 0:
        return 1.0
    k = max(wins, losses)
    tail = sum(comb(n, i) for i in range(k, n + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def pool(tests: list[Test], key) -> list[Lesson]:
    """Lessons grouped by ``key(test, result)`` -> (group key, label), or None to leave a result out.

    Only counted tests (closed, not excluded) and only results with a verdict; each platform's
    result counts once. Busiest groups first.
    """
    lessons: dict[str, Lesson] = {}
    seen_tests: dict[str, set[int]] = defaultdict(set)
    for test in tests:
        if not test.counted:
            continue
        for result in test.platform_results:
            group = key(test, result)
            if group is None or result.winner is None:
                continue
            group_key, label = group
            lesson = lessons.setdefault(group_key, Lesson(group_key, label))
            seen_tests[group_key].add(test.id)
            if result.winner == "tie":
                lesson.ties += 1
            elif result.winner == "B":
                lesson.b_wins += 1
            elif result.winner == "A":
                lesson.a_wins += 1
            if result.lift is not None:
                lesson.lifts.append(result.lift)
    for group_key, lesson in lessons.items():
        lesson.tests = len(seen_tests[group_key])
    return sorted(lessons.values(), key=lambda lesson: (-(lesson.decided + lesson.ties), lesson.label))


def by_kind(tests: list[Test]) -> list[Lesson]:
    return pool(tests, lambda t, r: (t.change_kind, t.kind_label))


def by_kind_and_platform(tests: list[Test], platform_names: dict[str, str]) -> list[Lesson]:
    return pool(tests, lambda t, r: (f"{t.change_kind}|{r.platform}",
                                     f"{t.kind_label} · {platform_names.get(r.platform, r.platform)}"))


def by_style(tests: list[Test]) -> list[Lesson]:
    """Wording tests by the kind of rewrite B was ("as a question"); B written by hand is "own words"."""
    return pool(tests, lambda t, r: ((t.style or "own words"), (t.style or "own words").capitalize())
                if t.change_kind == "wording" else None)


def guesses(tests: list[Test]) -> list[Test]:
    """Finished tests with a written expectation, newest first, to set the guess beside the result."""
    done = [t for t in tests if t.status == "closed" and (t.expectation or "").strip()]
    return sorted(done, key=lambda t: (t.closed_at is not None, t.closed_at or 0), reverse=True)


def result_line(result: Result, names: dict[str, str]) -> str:
    """ "Bluesky: B won, +40% per 1k followers (day 7)" """
    where = names.get(result.platform, result.platform)
    day = f"day {result.checkpoint}" if result.checkpoint else "no reading in common"
    basis = "per 1k followers" if result.per_follower else "interactions"
    if result.winner == "tie":
        return f"{where}: a tie ({day})"
    if result.winner:
        lead = f", +{result.margin_pct}% {basis}" if result.margin_pct is not None else f", ahead on {basis}"
        return f"{where}: {result.winner} won{lead} ({day})"
    return f"{where}: nothing to compare ({day})"
