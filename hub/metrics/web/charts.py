"""Charts drawn on the server as SVG, with a small script for hover (static/charts.js).

The plot is an SVG stretched to its box (lines keep 2px with ``non-scaling-stroke``); the axis
labels, end dots and tooltip are HTML laid over it, so text stays readable on a phone. Every
chart carries its numbers as a table too, so nothing needs a mouse. Colours are roles
(``--series-1`` ...), defined for light and dark in static/app.css.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

from markupsafe import Markup, escape


def short_day(d, with_year: bool = False) -> str:
    """'Oct 3' for an axis ('Oct 3, 2025' when the chart spans years). No %-d: it is glibc-only."""
    return f"{d:%b} {d.day}" + (f", {d.year}" if with_year else "")


def compact(value: float | int | None) -> str:
    """1,284 / 12.9K / 4.2M: in full under 10,000, compact above."""
    if value is None:
        return "–"
    v = float(value)
    if abs(v) < 10_000:
        return f"{v:,.0f}" if v == int(v) or abs(v) >= 100 else f"{v:,.1f}"
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= size:
            shown = v / size
            return f"{shown:.1f}".rstrip("0").rstrip(".") + suffix if abs(shown) < 100 else f"{shown:.0f}{suffix}"
    return f"{v:,.0f}"


def full(value: float | int | None, places: int = 0) -> str:
    if value is None:
        return "–"
    return f"{value:,.{places}f}"


def nice_ticks(top: float, count: int = 4) -> list[float]:
    """Round tick values from 0 to at least ``top``: steps of 1, 2 or 5 times a power of ten."""
    if top <= 0:
        return [0, 1]
    raw = top / count
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)
    ticks, v = [0.0], 0.0
    while v < top:
        v += step
        ticks.append(round(v, 10))
    return ticks


@dataclass
class Series:
    name: str
    slot: int  # 1-based categorical slot; follows the entity, never its rank
    values: list[float]


@dataclass
class LineChart:
    title: str
    labels: list[str]  # one per point, shown in the tooltip and table
    series: list[Series]
    unit: str = ""  # appended in the tooltip, e.g. "views"
    places: int = 0
    short_labels: list[str] | None = None  # for the axis; the tooltip and table keep ``labels``
    axis_count: int = 5  # labels along the axis (a phone shows only the first and last)
    axis_labels: list[tuple[float, str]] = field(default_factory=list)
    ticks: list[float] = field(default_factory=list)
    id: str = "chart"
    #: Shaded stretches behind the lines (breaks): {"x1", "x2", "name", "dates"} in % across.
    bands: list[dict[str, Any]] = field(default_factory=list)
    #: The era strip under the axis, same shape; neighbours touch.
    strip: list[dict[str, Any]] = field(default_factory=list)
    #: Per point, what era or break it falls in, for the tooltip ("" for none).
    notes: list[str] = field(default_factory=list)
    #: Points marked with a thin vertical line (x in %, and what happened), e.g. a share on socials.
    marks: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        top = max((v for s in self.series for v in s.values), default=0)
        low = min((v for s in self.series for v in s.values), default=0)
        if low < 0:
            # A change can be a loss: ticks below zero in the same steps as above it.
            up = nice_ticks(max(top, 0))
            step = up[1] - up[0] if len(up) > 1 else 1
            down = nice_ticks(-low)
            step = max(step, down[1] - down[0] if len(down) > 1 else 1)
            below = [-step * k for k in range(math.ceil(-low / step), 0, -1)]
            above = [step * k for k in range(0, max(math.ceil(top / step), 0) + 1)] if top > 0 else [0.0]
            self.ticks = [round(t, 10) for t in below + above]
        else:
            self.ticks = nice_ticks(top)
        n = len(self.labels)
        if n:
            wanted = min(n, self.axis_count)
            picks = sorted({round(i * (n - 1) / max(wanted - 1, 1)) for i in range(wanted)})
            shown = self.short_labels or self.labels
            self.axis_labels = [(self.x(i), shown[i]) for i in picks]

    @property
    def top(self) -> float:
        return self.ticks[-1] or 1

    @property
    def bottom(self) -> float:
        return min(self.ticks[0], 0)

    def x(self, i: int) -> float:
        """Position of point i across the plot, 0..100 (%)."""
        n = len(self.labels)
        return 50.0 if n <= 1 else i * 100 / (n - 1)

    def y(self, v: float) -> float:
        """Position of a value down the plot, 0 (top) .. 100 (%)."""
        span = (self.top - self.bottom) or 1
        return 100 - (min(max(v, self.bottom), self.top) - self.bottom) / span * 100

    def path(self, s: Series) -> str:
        return " ".join(f"{'M' if i == 0 else 'L'}{self.x(i) * 10:.1f} {self.y(v) * 10:.1f}" for i, v in enumerate(s.values))

    def area(self, s: Series) -> str:
        zero = self.y(0) * 10
        return f"{self.path(s)} L{self.x(len(s.values) - 1) * 10:.1f} {zero:.1f} L{self.x(0) * 10:.1f} {zero:.1f} Z"

    def end_labels(self) -> list[tuple[Series, float, str]]:
        """Values at the line ends, only where they do not crowd each other (the legend carries identity)."""
        ends = [(s, self.y(s.values[-1])) for s in self.series if s.values]
        ends.sort(key=lambda e: e[1])
        if any(b[1] - a[1] < 12 for a, b in zip(ends, ends[1:], strict=False)):
            return []
        return [(s, y, full(s.values[-1], self.places)) for s, y in ends]

    def span(self, first: int, last: int) -> tuple[float, float]:
        """Left and right (%) of points first..last, reaching half a step past each end so that
        neighbouring stretches meet and a one-point stretch still has width."""
        n = len(self.labels)
        half = 50.0 if n <= 1 else 50 / (n - 1)
        return max(self.x(first) - half, 0.0), min(self.x(last) + half, 100.0)

    @property
    def data(self) -> Markup:
        """What the hover script reads; names go in with textContent there, never as HTML."""
        return Markup(escape(json.dumps({
            "labels": self.labels, "unit": self.unit, "places": self.places, "notes": self.notes,
            "series": [{"name": s.name, "slot": s.slot, "values": s.values} for s in self.series]})))


@dataclass
class Bar:
    label: str
    value: float
    note: str = ""


def bars(items: list[Bar]) -> list[dict[str, Any]]:
    """Horizontal bars as widths (% of the largest), for the template."""
    top = max((b.value for b in items), default=0) or 1
    return [{"label": b.label, "value": b.value, "note": b.note, "width": max(b.value, 0) / top * 100} for b in items]


def sparkline(values: list[float]) -> str:
    """An SVG path (0..1000 box) for a small trend line; empty with fewer than two points."""
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    n = len(values)
    return " ".join(f"{'M' if i == 0 else 'L'}{i * 1000 / (n - 1):.1f} {900 - (v - lo) / span * 800:.1f}" for i, v in enumerate(values))


@dataclass
class StackChart:
    """Stacked columns, one per period: what each total is made of (the interaction mix). Drawn as
    HTML (a column of segments) over the same y-axis as the line charts, with a legend, a title on
    every segment for hover, and the numbers as a table."""
    title: str
    labels: list[str]
    series: list[Series]  # bottom first; ``slot`` picks the colour (mix-1 ...)
    short_labels: list[str] | None = None
    axis_count: int = 5
    ticks: list[float] = field(default_factory=list)
    axis_labels: list[tuple[float, str]] = field(default_factory=list)
    id: str = "stack"

    def __post_init__(self) -> None:
        self.ticks = nice_ticks(max(self.totals(), default=0))
        n = len(self.labels)
        if n:
            wanted = min(n, self.axis_count)
            picks = sorted({round(i * (n - 1) / max(wanted - 1, 1)) for i in range(wanted)})
            shown = self.short_labels or self.labels
            self.axis_labels = [(self.x(i), shown[i]) for i in picks]

    def totals(self) -> list[float]:
        return [sum(max(s.values[i] or 0, 0) for s in self.series) for i in range(len(self.labels))]

    @property
    def top(self) -> float:
        return self.ticks[-1] or 1

    def x(self, i: int) -> float:
        """The middle of column i, 0..100 (%)."""
        n = len(self.labels)
        return (i + 0.5) * 100 / n if n else 50.0

    def y(self, v: float) -> float:
        return 100 - min(max(v, 0), self.top) / self.top * 100

    def columns(self) -> list[dict[str, Any]]:
        """Per period: its label, total, and segments (bottom first) as heights in % of the plot."""
        out = []
        for i, label in enumerate(self.labels):
            segs = [{"name": s.name, "slot": s.slot, "value": s.values[i] or 0,
                     "height": max(s.values[i] or 0, 0) / self.top * 100} for s in self.series]
            out.append({"label": label, "total": sum(sg["value"] for sg in segs), "segments": [sg for sg in segs if sg["height"] > 0]})
        return out
