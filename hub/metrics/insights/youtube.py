"""What shapes a video's results: audience retention overall, length, and title.

Pure functions over the rows ``web.queries.video_metrics`` and ``retention_curves`` return, so each
is testable with a list of dicts and nothing here touches the database.

- **Shorts, videos and live streams are never mixed.** A Short is watched in a loop and a
  live stream is a different kind of viewing, so each analysis is done per kind; one pooled curve
  would just be the Shorts curve.
- **Typical, not total.** Figures are the *median* video of a group, because a few hits would
  otherwise be the whole answer. Retention is also given weighted by views ("the audience").
- **Fair comparisons.** Views are those of the first 28 days of a video's life (an old video does
  not win by being old), rates are per 1,000 views, and a video under ``MIN_VIEWS`` views has no
  rate or watch percentage because a rate on a handful of views is noise.
- **Correlation, not cause.** A group of fewer than ``MIN_GROUP`` videos is shown but never
  ranked; the pages say that a title and its topic cannot be told apart in this data.
"""
from __future__ import annotations

import statistics
import unicodedata
from collections import defaultdict
from datetime import date, datetime
from typing import Any

from . import emotions, text

KINDS = ("short", "video", "live")
KIND_NAMES = {"short": "Shorts", "video": "Videos", "live": "Live streams"}
KIND_ONE = {"short": "Short", "video": "Video", "live": "Live stream"}
MIN_VIEWS = 100
MIN_GROUP = 5
#: Fewest videos of a kind before it is analysed at all.
MIN_VIDEOS = 10
#: Fewest videos before a link with length is stated.
MIN_CORRELATION = 10
AGE_DAYS = 28

#: The numbers compared: key -> label.
METRICS = {
    "views_28": "Views, first 28 days", "avp": "Average % watched", "likes": "Likes per 1,000 views",
    "comments": "Comments per 1,000 views", "shares": "Shares per 1,000 views", "subs": "Net subscribers per 1,000 views",
    "ctr": "Thumbnail click-through, % of impressions",
}
SHORT_METRICS = {"views_28": "Views", "avp": "Watched", "likes": "Likes", "comments": "Comments", "shares": "Shares", "subs": "Subs",
                 "ctr": "Clicks"}
#: Fewest thumbnail impressions before a video has a click-through rate: a rate on a few dozen
#: impressions is noise, as a like rate on a few views is.
MIN_IMPRESSIONS = 200

#: Length bands per kind: (upper limit in seconds, exclusive; None = no limit, label).
LENGTHS: dict[str, tuple[tuple[int | None, str], ...]] = {
    "short": ((15, "under 15 s"), (30, "15–29 s"), (45, "30–44 s"), (60, "45–59 s"), (None, "1 min or more")),
    "video": ((180, "under 3 min"), (300, "3–5 min"), (600, "5–10 min"), (1200, "10–20 min"), (None, "20 min or more")),
    "live": ((1800, "under 30 min"), (3600, "30–60 min"), (7200, "1–2 hours"), (None, "2 hours or more")),
}


# ---- Retention, overall --------------------------------------------------------------------


def aggregate_retention(curves: dict[int, list[tuple[float, float]]], videos: list[dict[str, Any]]) -> dict[str, dict]:
    """One retention curve per kind, from every video that has one.

    Position is the share of the video elapsed, so a 20-second Short and a 40-minute video line up.
    ``audience`` weights each video by its views (what a viewer of this kind of video tends to
    get), ``typical`` is the median video. Both are in % of the starting audience; over 100 means
    replays. Kinds with no curve are left out.
    """
    by_id = {v["id"]: v for v in videos}
    out: dict[str, dict] = {}
    for kind in KINDS:
        members = [(by_id[i], c) for i, c in curves.items() if i in by_id and by_id[i]["kind"] == kind]
        if not members:
            continue
        at: dict[float, list[tuple[float, float]]] = defaultdict(list)  # ratio -> [(value, weight)]
        for v, curve in members:
            weight = max(v["views"], 1)
            for ratio, value in curve:
                at[ratio].append((value, weight))
        points = []
        for ratio in sorted(at):
            vals = at[ratio]
            weighted = sum(x * w for x, w in vals) / sum(w for _, w in vals)
            points.append({"ratio": ratio, "audience": weighted * 100, "typical": statistics.median(x for x, _ in vals) * 100,
                           "videos": len(vals)})
        out[kind] = {"videos": len(members), "points": points,
                     "of": sum(1 for v in videos if v["kind"] == kind),
                     "at": {p: _nearest(points, p) for p in (0.1, 0.25, 0.5, 0.75, 1.0)}}
    return out


def _nearest(points: list[dict], ratio: float) -> dict | None:
    return min(points, key=lambda p: abs(p["ratio"] - ratio), default=None)


# ---- The opening ---------------------------------------------------------------------------

#: The early moment each kind is judged at: a Short is kept or swiped in its first seconds, a
#: video's opening is about its first half minute, a live stream starts slower still.
EARLY_SECONDS = {"short": 3, "video": 30, "live": 60}
#: The same, as a share of the video, so long and short videos can be compared too.
EARLY_RATIO = 0.10
OPENING_SHOWN = 5


def watch_at(curve: list[tuple[float, float]], ratio: float) -> float | None:
    """The share still watching at ``ratio`` of the way through, read between the curve's points
    (YouTube gives one per 1%); None outside the curve."""
    if not curve or ratio < curve[0][0] or ratio > curve[-1][0]:
        return None
    for (r0, w0), (r1, w1) in zip(curve, curve[1:], strict=False):
        if r0 <= ratio <= r1:
            return w0 if r1 == r0 else w0 + (w1 - w0) * (ratio - r0) / (r1 - r0)
    return curve[-1][1] if ratio == curve[-1][0] else None


def opening_hold(curve: list[tuple[float, float]] | None, kind: str, duration: int | None) -> dict[str, Any] | None:
    """How much of the starting audience is still there early on, in %: at the kind's early moment
    (``seconds``) and at 10% through. None without a curve. Over 100 means replays (Shorts loop)."""
    if not curve:
        return None
    seconds = EARLY_SECONDS.get(kind, 30)
    at_s = watch_at(curve, seconds / duration) if duration and duration > seconds else None
    at_r = watch_at(curve, EARLY_RATIO)
    if at_s is None and at_r is None:
        return None
    return {"seconds": seconds, "at_seconds": at_s * 100 if at_s is not None else None,
            "at_ratio": at_r * 100 if at_r is not None else None}


def opening_table(curves: dict[int, list[tuple[float, float]]], videos: list[dict[str, Any]], kind: str,
                  today: date) -> dict | None:
    """For one kind: each video's opening, the typical one, the best and weakest few, and whether a
    better opening goes with more views in the first 28 days."""
    rows = []
    for v in videos:
        if v["kind"] != kind or v["id"] not in curves:
            continue
        hold = opening_hold(curves[v["id"]], kind, v["duration"])
        if hold is None:
            continue
        rows.append({**hold, "key": v["key"], "title": v["title"], "duration": v["duration"],
                     "views_28": metric_values(v, today)["views_28"]})
    if not rows:
        return None
    key = "at_seconds" if sum(1 for r in rows if r["at_seconds"] is not None) >= len(rows) / 2 else "at_ratio"
    ranked = sorted((r for r in rows if r[key] is not None), key=lambda r: -r[key])
    pairs = [(r[key], r["views_28"]) for r in ranked if r["views_28"] is not None]
    rho = spearman([a for a, _ in pairs], [b for _, b in pairs]) if len(pairs) >= MIN_CORRELATION else None
    enough = len(ranked) >= 2 * OPENING_SHOWN

    def median(field: str) -> float | None:
        have = [r[field] for r in rows if r[field] is not None]
        return statistics.median(have) if have else None

    return {"videos": len(rows), "key": key, "seconds": EARLY_SECONDS.get(kind, 30),
            "typical_seconds": median("at_seconds"), "typical_ratio": median("at_ratio"),
            "best": ranked[:OPENING_SHOWN] if enough else ranked, "weakest": list(reversed(ranked[-OPENING_SHOWN:])) if enough else [],
            "ranked": enough, "link": {"rho": rho, "n": len(pairs), "words": describe_link(rho, "a better opening")}}


# ---- Length --------------------------------------------------------------------------------


def length_band(kind: str, seconds: int | None) -> str | None:
    if seconds is None:
        return None
    for limit, label in LENGTHS.get(kind, ()):
        if limit is None or seconds < limit:
            return label
    return None


def metric_values(v: dict[str, Any], today: date) -> dict[str, float | None]:
    """The compared numbers for one video; None where the video cannot be judged on one."""
    published = v["published"]
    published_day = published.date() if isinstance(published, datetime) else published
    aged = published_day is not None and (today - published_day).days >= AGE_DAYS
    seen = v["views"] >= MIN_VIEWS
    return {
        "views_28": float(v["views_28"]) if aged else None,
        "avp": v["avp"] if seen and v["avp"] is not None else None,
        "likes": v["likes"] / v["views"] * 1000 if seen else None,
        "comments": v["comments"] / v["views"] * 1000 if seen else None,
        "shares": v["shares"] / v["views"] * 1000 if seen else None,
        "subs": v["subs"] / v["views"] * 1000 if seen else None,
        # Only from the days the reach report covers (it began in November 2026), however old the video.
        "ctr": v["clicks"] / v["rated"] * 100 if v.get("rated", 0) >= MIN_IMPRESSIONS else None,
    }


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Rank correlation, -1..1 (+1: the longer, the more). None when it cannot be worked out."""
    if len(xs) < MIN_CORRELATION or len(xs) != len(ys):
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    if sx == 0 or sy == 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True)) / (sx * sy)


def describe_link(rho: float | None, more: str = "longer") -> str:
    """The link between length (or ``more`` of something else) and a number, in words."""
    if rho is None:
        return "too few videos"
    size = abs(rho)
    if size < 0.1:
        return "no clear link"
    strength = "a weak link" if size < 0.3 else "a moderate link" if size < 0.5 else "a strong link"
    return f"{strength}: {more} is {'higher' if rho > 0 else 'lower'}"


def length_effects(videos: list[dict[str, Any]], kind: str, today: date) -> dict | None:
    """For one kind: the median video in each length band, and the link between length and each number."""
    mine = [v for v in videos if v["kind"] == kind and v["duration"]]
    if len(mine) < MIN_VIDEOS:
        return None
    labelled: dict[str, list] = {label: [] for _, label in LENGTHS[kind]}
    for v in mine:
        labelled[length_band(kind, v["duration"])].append(v)
    rows = []
    for _, label in LENGTHS[kind]:
        group = labelled[label]
        values = [metric_values(v, today) for v in group]
        medians = {}
        for key in METRICS:
            have = [x[key] for x in values if x[key] is not None]
            medians[key] = statistics.median(have) if have else None
        rows.append({"label": label, "videos": len(group), "rated": sum(1 for x in values if x["avp"] is not None),
                     "median": medians, "thin": len(group) < MIN_GROUP})
    links = {}
    for key in METRICS:
        pairs = [(v["duration"], m[key]) for v in mine if (m := metric_values(v, today))[key] is not None]
        rho = spearman([float(a) for a, _ in pairs], [float(b) for _, b in pairs])
        links[key] = {"rho": rho, "n": len(pairs), "words": describe_link(rho)}
    return {"videos": len(mine), "rows": rows, "links": links,
            "shortest": min(v["duration"] for v in mine), "longest": max(v["duration"] for v in mine)}


# ---- Shows ---------------------------------------------------------------------------------

NO_SHOW = "No show"


def show_effects(videos: list[dict[str, Any]], kind: str, today: date) -> dict | None:
    """For one kind: the median video of each show (``v["show"]``, set by the Shows page), and of
    the videos in none. Shows are compared within a kind only, as everything here."""
    mine = [v for v in videos if v["kind"] == kind]
    if not mine or not any(v.get("show") for v in mine):
        return None
    groups: dict[str, list] = defaultdict(list)
    for v in mine:
        groups[v.get("show") or NO_SHOW].append(v)
    rows = []
    for label, group in groups.items():
        values = [metric_values(v, today) for v in group]
        medians = {}
        for key in METRICS:
            have = [x[key] for x in values if x[key] is not None]
            medians[key] = statistics.median(have) if have else None
        rows.append({"label": label, "videos": len(group), "median": medians, "thin": len(group) < MIN_GROUP})
    rows.sort(key=lambda r: (r["label"] == NO_SHOW, r["thin"], -r["videos"], r["label"]))
    return {"videos": len(mine), "rows": rows}


# ---- Titles --------------------------------------------------------------------------------

_QUESTION_START = ("how", "why", "what", "who", "when", "where", "which", "is", "are", "can", "do", "does", "did", "will", "should")


def _has_emoji(title: str) -> bool:
    return any(unicodedata.category(ch) == "So" and ord(ch) > 0x2100 for ch in title)


def title_features(title: str) -> dict[str, str]:
    """What can be said about a title before anyone has seen the video: feature -> value label."""
    plain = text.clean(title)
    letters = text._WORD.findall(plain)
    first = letters[0].lower() if letters else ""
    features = {
        "length": "under 30 characters" if len(title) < 30 else "30–49 characters" if len(title) < 50
        else "50–69 characters" if len(title) < 70 else "70 characters or more",
        "words": "1–4 words" if len(letters) <= 4 else "5–8 words" if len(letters) <= 8 else "9 or more words",
        "question": "a question" if "?" in title or first in _QUESTION_START else "not a question",
        "number": "has a number" if any(ch.isdigit() for ch in title) else "no number",
        "separator": "has a colon, dash or pipe" if any(ch in title for ch in ":|–—") or " - " in title else "no colon, dash or pipe",
        "caps": "has an ALL-CAPS word" if any(w.isupper() and len(w) >= 3 for w in letters) else "no ALL-CAPS word",
        "exclaim": "has an exclamation mark" if "!" in title else "no exclamation mark",
        "emoji": "has an emoji" if _has_emoji(title) else "no emoji",
        "hashtag": "has a hashtag" if "#" in title else "no hashtag",
        "you": "speaks to “you”" if any(w.lower().replace("’", "'") in ("you", "your", "you're", "yours") for w in letters) else "does not say “you”",
        "tone": text.sentiment_label(text.sentiment(title)),
    }
    if emotions.available():
        features["emotion"] = emotions.dominant(emotions.analyse(plain)[0])
    return features


TITLE_FEATURE_NAMES = {
    "length": "Length", "words": "Words", "question": "Question", "number": "Number", "separator": "Colon, dash or pipe",
    "caps": "ALL CAPS", "exclaim": "Exclamation mark", "emoji": "Emoji", "hashtag": "Hashtag", "you": "Speaking to “you”",
    "tone": "Tone", "emotion": "Emotion", "show": "Show",
}


def _baselines(values: list[dict[str, float | None]]) -> dict[str, float]:
    """The usual of each number: the median, or the mean where the median is 0 (shares, mostly)."""
    out = {}
    for key in METRICS:
        have = [x[key] for x in values if x[key] is not None]
        if not have:
            continue
        usual = statistics.median(have)
        usual = usual if usual > 0 else statistics.fmean(have)
        if usual > 0:
            out[key] = usual
    return out


def _lifts(members: list[dict[str, float | None]], baseline: dict[str, float]) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for key in METRICS:
        have = [m[key] / baseline[key] for m in members if key in baseline and m[key] is not None]
        out[key] = round(statistics.median(have), 2) if have else None
    return out


def analyse_titles(videos: list[dict[str, Any]], kind: str, today: date, *, words_shown: int = 12) -> dict | None:
    """How titles go with results, for one kind. A lift of 1.0 is the usual video of this kind,
    1.5 is half as much again; each is the median of the videos in the group."""
    mine = [v for v in videos if v["kind"] == kind and v["title"]]
    if len(mine) < MIN_VIDEOS:
        return None
    values = [metric_values(v, today) for v in mine]
    baseline = _baselines(values)
    # The show is not wording, but it is what a title is most easily confused with (a topic), so it
    # sits beside the wording to be read against it. Only for videos that have one.
    entries = list(zip(mine, ({**title_features(v["title"]), **({"show": v["show"]} if v.get("show") else {})}
                              for v in mine), values, strict=True))
    table = []
    for feature, name in TITLE_FEATURE_NAMES.items():
        by_value: dict[str, list[dict]] = defaultdict(list)
        for _, feats, m in entries:
            if feature in feats:
                by_value[feats[feature]].append(m)
        if len(by_value) < 2:
            continue
        rows = [{"label": label, "videos": len(ms), "lifts": _lifts(ms, baseline), "thin": len(ms) < MIN_GROUP}
                for label, ms in by_value.items()]
        rows.sort(key=lambda r: (r["thin"], r["label"]))
        table.append({"key": feature, "name": name, "rows": rows})
    by_word: dict[str, list[dict]] = defaultdict(list)
    for v, _, m in entries:
        for word in set(text.words(v["title"])):
            by_word[word].append(m)
    words = []
    for word, ms in by_word.items():
        if len(ms) < MIN_GROUP:
            continue
        lifts = _lifts(ms, baseline)
        have = [x for x in lifts.values() if x is not None]
        if have:
            words.append({"word": word, "videos": len(ms), "lifts": lifts, "overall": round(statistics.fmean(have), 2)})
    words.sort(key=lambda w: (-w["overall"], w["word"]))
    best = words[:words_shown]
    worst = list(reversed(words[words_shown:]))[:words_shown]
    return {"videos": len(mine), "features": table, "best_words": best, "worst_words": worst,
            "words_found": len(words), "rated": sum(1 for m in values if m["avp"] is not None),
            "baseline": {k: round(v, 2) for k, v in baseline.items()}}
