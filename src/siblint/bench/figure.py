"""Draw the results figure, ``docs/results.svg``, from ``bench/results.json``.

The README may only show numbers that a command in the repository produces, and
that holds for its figure as it does for its tables.  ``siblint bench figure``
writes the file, ``siblint bench figure --check`` says whether the committed one
is current, and a test compares the two.

The figure has one panel per benchmark, both on the same 0 to 100 scale: recall@k
of siblint and of the two baselines, for every ``k`` the tables report.  Each bar
carries its number in the format of the tables, so the figure can be checked
against them by eye, and the three systems are drawn alike: same bar width, same
ink, no emphasis.

The file is plain SVG 1.1 put together from strings: presentation attributes
only, no style sheet, script, font, image or link.  Nothing in it depends on the
clock, the machine or the locale, and every coordinate goes through one
formatter, so a results document always gives the same bytes.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from siblint.bench.corpus import KS
from siblint.bench.run import SYSTEM_BY_NAME

__all__ = ["FigureError", "Panel", "Series", "panels", "percent", "render"]

DATA_FILE = "bench/results.json"
BENCHMARKS = (("A", "multi-site fixes"), ("B", "follow-up fixes"))

# Geometry, in user units of the view box.
WIDTH = 760
HEIGHT = 412
MARGIN = 24  # card edge to the text that starts a row
PLOT_LEFT = (72, 436)  # left edge of each panel's plot area
PLOT_WIDTH = 300
PLOT_TOP = 124  # y of 100 percent
PLOT_HEIGHT = 220
BASE = PLOT_TOP + PLOT_HEIGHT  # y of 0 percent
GRID = (25, 50, 75, 100)
BAR_WIDTH = 24
BAR_GAP = 4
CORNER = 4  # radius of a bar's data end; the baseline end stays square
LEGEND_LEFT = (24, 108, 240)

# The card is opaque so that it reads the same on a light and on a dark page.
SURFACE = "#ffffff"
BORDER = "#d0d7de"
INK = "#191919"  # titles and the numbers on the bars
MUTED = "#666666"  # axis, legend and caption text: 5.7:1 on the surface
GRIDLINE = "#e7e7e7"
AXIS = "#c2c2c2"
FONT = "system-ui, -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"

TITLE = "Missed sites found in the top k candidates"
SUBTITLE = (
    "recall@k in percent: the share of the sites a patch missed that are in the top k "
    "candidates. Both panels use one scale."
)


class FigureError(ValueError):
    """The results document lacks something the figure plots."""


@dataclass(frozen=True)
class Series:
    """One system: its key in the results document and the fill of its bars."""

    name: str
    color: str

    @property
    def title(self) -> str:
        return SYSTEM_BY_NAME[self.name].title


# Three hues, each with a contrast of at least 3.5:1 against the surface.  No
# system gets a grey, which would read as de-emphasis.
SERIES = (Series("siblint", "#257de0"), Series("grep", "#e0621a"), Series("clone", "#00967e"))


@dataclass(frozen=True)
class Panel:
    """What one panel shows: a benchmark, its size, and recall@k per system."""

    name: str
    title: str
    corpus: str
    recall: tuple[tuple[float, ...], ...]  # recall[i][j] is KS[i] for SERIES[j], from 0 to 1


def percent(share: float) -> str:
    """A share from 0 to 1 as the tables print it: percent with one decimal."""
    return f"{100.0 * share:.1f}"


def panels(results: Mapping[str, Any]) -> list[Panel]:
    """One panel per benchmark, read from a results document."""
    out = []
    for name, subject in BENCHMARKS:
        try:
            bench = results["benchmarks"][name]
            recall = tuple(
                tuple(_share(bench["systems"][series.name][f"recall@{k}"]) for series in SERIES)
                for k in KS
            )
            corpus = _corpus(bench)
        except KeyError as exc:
            raise FigureError(
                f"benchmark {name} has no {exc.args[0]!r}: the figure plots recall@k of "
                f"{', '.join(series.name for series in SERIES)} on benchmarks A and B"
            ) from None
        out.append(Panel(name, f"Benchmark {name}: {subject}", corpus, recall))
    return out


def render(results: Mapping[str, Any]) -> str:
    """The whole SVG document for a results document, ending in a newline."""
    shown = panels(results)
    root: dict[str, str | float] = {
        "xmlns": "http://www.w3.org/2000/svg",
        "width": WIDTH,
        "height": HEIGHT,
        "viewBox": f"0 0 {WIDTH} {HEIGHT}",
        "role": "img",
        "aria-labelledby": "results-title results-desc",
        "font-family": FONT,
    }
    lines = [
        f"<svg {_attributes(root)}>",
        _element("title", {"id": "results-title"}, f"{TITLE}: siblint and two baselines"),
        _element("desc", {"id": "results-desc"}, _description(shown)),
        _card(),
        _text(MARGIN, 34, TITLE, size=15, fill=INK, bold=True),
        _text(MARGIN, 54, SUBTITLE, size=12),
        *_legend(80),
        _axis_title(PLOT_LEFT[0] - 38),
    ]
    for panel, left in zip(shown, PLOT_LEFT, strict=True):
        lines += _panel(panel, left)
    lines.append(_text(MARGIN, HEIGHT - 19, _caption(shown), size=11))
    return "\n".join([lines[0], *(f"  {line}" for line in lines[1:]), "</svg>"]) + "\n"


# -- data -------------------------------------------------------------------------


def _share(value: Any) -> float:
    share = float(value)
    if not 0.0 <= share <= 1.0:
        raise FigureError(f"recall of {share!r} is not a share from 0 to 1")
    return share


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _corpus(bench: Mapping[str, Any]) -> str:
    """``242 cases, 672 seeded runs, 22 projects``; runs are named where they differ from cases."""
    parts = [_count(bench["cases"], "case")]
    if bench["tasks"] != bench["cases"]:
        parts.append(_count(bench["tasks"], "seeded run"))
    parts.append(_count(len(bench["projects"]), "project"))
    return ", ".join(parts)


def _caption(shown: list[Panel]) -> str:
    sizes = " ".join(f"{panel.name}: {panel.corpus}." for panel in shown)
    return f"{sizes} Data: {DATA_FILE}"


def _description(shown: list[Panel]) -> str:
    """The plotted numbers in words, for a reader who cannot see the bars."""
    sentences = [
        "Two panels of grouped bars on one scale from 0 to 100 percent, one bar per system "
        "for each k."
    ]
    for panel in shown:
        groups = []
        for k, row in zip(KS, panel.recall, strict=True):
            values = ", ".join(
                f"{series.title} {percent(share)}"
                for series, share in zip(SERIES, row, strict=True)
            )
            groups.append(f"recall@{k}: {values}")
        sentences.append(f"{panel.title} ({panel.corpus}). {'; '.join(groups)}.")
    return " ".join(sentences)


# -- drawing ----------------------------------------------------------------------


def _num(value: float) -> str:
    """A coordinate with at most two decimals and no trailing zeros."""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _attributes(attributes: Mapping[str, str | float]) -> str:
    """``name="value"`` pairs in the given order; numbers go through ``_num``."""
    return " ".join(
        f"{key}={quoteattr(value if isinstance(value, str) else _num(value))}"
        for key, value in attributes.items()
    )


def _element(name: str, attributes: Mapping[str, str | float], text: str | None = None) -> str:
    """One element on one line, with its text escaped."""
    head = f"{name} {_attributes(attributes)}"
    return f"<{head}/>" if text is None else f"<{head}>{escape(text)}</{name}>"


def _text(
    x: float,
    y: float,
    content: str,
    *,
    size: int,
    fill: str = MUTED,
    anchor: str = "start",
    bold: bool = False,
) -> str:
    attributes: dict[str, str | float] = {"x": x, "y": y, "font-size": size, "fill": fill}
    if anchor != "start":
        attributes["text-anchor"] = anchor
    if bold:
        attributes["font-weight"] = 600
    return _element("text", attributes, content)


def _card() -> str:
    """The opaque background with a hairline border, inset so the stroke is not clipped."""
    return _element(
        "rect",
        {
            "x": 0.5,
            "y": 0.5,
            "width": WIDTH - 1,
            "height": HEIGHT - 1,
            "rx": 6,
            "fill": SURFACE,
            "stroke": BORDER,
        },
    )


def _legend(baseline: float) -> list[str]:
    """A swatch and a name per system, in the order of the bars."""
    out = []
    for series, left in zip(SERIES, LEGEND_LEFT, strict=True):
        swatch = {"x": left, "y": baseline - 10, "width": 11, "height": 11, "rx": 2}
        out.append(_element("rect", {**swatch, "fill": series.color}))
        out.append(_text(left + 17, baseline, series.title, size=12, fill=INK))
    return out


def _axis_title(x: float) -> str:
    y = PLOT_TOP + PLOT_HEIGHT / 2
    return _element(
        "text",
        {
            "x": x,
            "y": y,
            "font-size": 11,
            "fill": MUTED,
            "text-anchor": "middle",
            "transform": f"rotate(-90 {_num(x)} {_num(y)})",
        },
        "recall@k (%)",
    )


def _panel(panel: Panel, left: float) -> list[str]:
    return [
        _text(left, PLOT_TOP - 16, panel.title, size=13, fill=INK, bold=True),
        *_grid(left),
        *_bars(panel, left),
    ]


def _y(share: float) -> float:
    return BASE - PLOT_HEIGHT * share


def _grid(left: float) -> list[str]:
    """Hairlines at 25, 50, 75 and 100, the baseline, and a number for each."""
    out = []
    for tick in (*GRID, 0):
        y = _y(tick / 100)
        line = {"x1": left, "y1": y + 0.5, "x2": left + PLOT_WIDTH, "y2": y + 0.5}
        out.append(_element("line", {**line, "stroke": GRIDLINE if tick else AXIS}))
        out.append(_text(left - 8, y + 4, str(tick), size=11, anchor="end"))
    return out


def _bars(panel: Panel, left: float) -> list[str]:
    """Per k: a bar and its number for every system, and the group's name under the axis."""
    slot = PLOT_WIDTH / len(KS)
    pitch = BAR_WIDTH + BAR_GAP
    inset = (slot - len(SERIES) * pitch + BAR_GAP) / 2
    out = []
    for i, (k, row) in enumerate(zip(KS, panel.recall, strict=True)):
        for j, (series, share) in enumerate(zip(SERIES, row, strict=True)):
            x = left + slot * i + inset + pitch * j
            if share > 0:
                out.append(_element("path", {"d": _bar(x, share), "fill": series.color}))
            middle = x + BAR_WIDTH / 2
            out.append(
                _text(middle, _y(share) - 5, percent(share), size=11, fill=INK, anchor="middle")
            )
        out.append(
            _text(left + slot * (i + 0.5), BASE + 19, f"recall@{k}", size=12, anchor="middle")
        )
    return out


def _bar(x: float, share: float) -> str:
    """Path of one bar: square on the baseline, rounded at the data end."""
    top = _y(share)
    r = min(CORNER, BASE - top, BAR_WIDTH / 2)
    right = x + BAR_WIDTH
    corner = f"A{_num(r)} {_num(r)} 0 0 1"
    return (
        f"M{_num(x)} {_num(BASE)}V{_num(top + r)}{corner} {_num(x + r)} {_num(top)}"
        f"H{_num(right - r)}{corner} {_num(right)} {_num(top + r)}V{_num(BASE)}Z"
    )
