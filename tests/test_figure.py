"""The results figure shows only what ``bench/results.json`` holds."""

from __future__ import annotations

import copy
import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from siblint.bench import figure
from siblint.bench.corpus import KS
from siblint.cli import main

ROOT = Path(__file__).resolve().parent.parent
RESULTS_JSON = ROOT / "bench" / "results.json"
FIGURE = ROOT / "docs" / "results.svg"
RESULTS = json.loads(RESULTS_JSON.read_text())
README = (ROOT / "README.md").read_text(encoding="utf-8")
SVG = "{http://www.w3.org/2000/svg}"
BENCHES = ("A", "B")
SYSTEMS = ("siblint", "grep", "clone")


def plotted(results: dict[str, Any]) -> list[float]:
    """Every share the figure draws, in drawing order: benchmark, then k, then system."""
    return [
        results["benchmarks"][bench]["systems"][system][f"recall@{k}"]
        for bench in BENCHES
        for k in KS
        for system in SYSTEMS
    ]


def stale_results() -> dict[str, Any]:
    """The committed results with one plotted number changed."""
    changed: dict[str, Any] = copy.deepcopy(RESULTS)
    changed["benchmarks"]["A"]["systems"]["siblint"]["recall@1"] = 0.999
    return changed


def test_committed_figure_is_current() -> None:
    """``siblint bench figure`` would change nothing."""
    assert FIGURE.read_text(encoding="utf-8") == figure.render(RESULTS), (
        "run `siblint bench figure`"
    )


def test_rendering_is_deterministic_plain_text() -> None:
    first = figure.render(RESULTS)
    assert first == figure.render(copy.deepcopy(RESULTS))
    assert first.isascii()
    assert first.endswith("</svg>\n")
    assert "\r" not in first
    assert "\t" not in first
    assert all(line == line.rstrip() for line in first.split("\n"))
    env = RESULTS["environment"]
    for machine in (env["date"], env["platform"], env["cpu"], env["python"]):
        assert machine not in first


def test_figure_is_self_contained_svg() -> None:
    text = FIGURE.read_text(encoding="utf-8")
    root = ET.fromstring(text)
    assert root.tag == f"{SVG}svg"
    assert root.get("role") == "img"
    assert root.get("viewBox") == f"0 0 {figure.WIDTH} {figure.HEIGHT}"
    for name in ("title", "desc"):
        described = root.find(f"{SVG}{name}")
        assert described is not None
        assert described.text
        assert described.get("id") in str(root.get("aria-labelledby")).split()
    allowed = {f"{SVG}{name}" for name in ("svg", "title", "desc", "rect", "line", "path", "text")}
    for element in root.iter():
        assert element.tag in allowed, element.tag
        for name, value in element.attrib.items():
            assert not name.endswith("href"), name
            assert not name.startswith("on"), name
            assert name != "style", name
            assert "url(" not in value, value
            assert "//" not in value, value
    assert "<script" not in text
    assert "href" not in text
    assert text.count("http") == 1  # the SVG namespace on the root element


def test_every_plotted_value_is_a_text_label() -> None:
    root = ET.fromstring(FIGURE.read_text(encoding="utf-8"))
    labels = Counter(element.text for element in root.iter(f"{SVG}text"))
    expected = Counter(figure.percent(share) for share in plotted(RESULTS))
    assert sum(expected.values()) == len(BENCHES) * len(KS) * len(SYSTEMS)
    for value, times in expected.items():
        assert labels[value] == times, value


def test_labels_are_the_numbers_of_the_readme_tables() -> None:
    for bench in BENCHES:
        systems = RESULTS["benchmarks"][bench]["systems"]
        for series in figure.SERIES:
            cells = [figure.percent(systems[series.name][f"recall@{k}"]) for k in KS]
            assert f"| {series.title} | {' | '.join(cells)} |" in README


def test_bars_share_one_scale_from_zero() -> None:
    """A bar's height is its share of the plot height, in both panels alike."""
    root = ET.fromstring(FIGURE.read_text(encoding="utf-8"))
    bars = list(root.iter(f"{SVG}path"))
    shares = plotted(RESULTS)
    assert len(bars) == len(shares)
    colors = [series.color for series in figure.SERIES]
    assert len(set(colors)) == len(colors)
    for index, (bar, share) in enumerate(zip(bars, shares, strict=True)):
        assert bar.get("fill") == colors[index % len(colors)]
        assert bar.get("stroke") is None
        found = re.fullmatch(r"M[\d.]+ ([\d.]+)V([\d.]+)A([\d.]+) .*V([\d.]+)Z", str(bar.get("d")))
        assert found is not None
        base, shoulder, radius, end = (float(number) for number in found.groups())
        assert base == end == figure.BASE
        assert shoulder - radius == pytest.approx(base - figure.PLOT_HEIGHT * share, abs=0.011)
    ticks = [
        int(str(element.text)) for element in root.iter(f"{SVG}text") if element.text.isdigit()
    ]
    assert sorted(set(ticks)) == [0, 25, 50, 75, 100]
    assert len(ticks) == 5 * len(BENCHES)


def test_caption_counts_come_from_the_results() -> None:
    a, b = (RESULTS["benchmarks"][bench] for bench in BENCHES)
    text = FIGURE.read_text(encoding="utf-8")
    caption = (
        f"A: {a['cases']} cases, {a['tasks']} seeded runs, {len(a['projects'])} projects. "
        f"B: {b['cases']} cases, {len(b['projects'])} projects. Data: bench/results.json"
    )
    assert f">{caption}</text>" in text
    for title in ("Benchmark A: multi-site fixes", "Benchmark B: follow-up fixes"):
        assert f">{title}</text>" in text
        assert f"### {title}\n" in README
    for series in figure.SERIES:
        assert f">{series.title}</text>" in text


def test_figure_command_checks_and_updates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    committed = FIGURE.read_bytes()
    target = tmp_path / "results.svg"
    target.write_bytes(committed)
    argv = ["bench", "figure", "--json", str(RESULTS_JSON), "--svg", str(target)]
    assert main([*argv, "--check"]) == 0
    assert "up to date" in capsys.readouterr().out

    target.write_bytes(committed.replace(b">46.8<", b">64.8<"))
    assert main([*argv, "--check"]) == 1
    assert "out of date" in capsys.readouterr().out
    assert target.read_bytes() != committed
    assert main(argv) == 0
    assert target.read_bytes() == figure.render(RESULTS).encode("ascii")
    assert main([*argv, "--check"]) == 0

    missing = tmp_path / "missing.svg"
    assert main([*argv[:-1], str(missing), "--check"]) == 1
    assert not missing.exists()
    assert FIGURE.read_bytes() == committed


def test_figure_command_reports_a_figure_drawn_from_other_results(tmp_path: Path) -> None:
    """The committed figure is stale as soon as a plotted number changes."""
    changed = tmp_path / "results.json"
    changed.write_text(json.dumps(stale_results()))
    target = tmp_path / "results.svg"
    target.write_bytes(FIGURE.read_bytes())
    argv = ["bench", "figure", "--json", str(changed), "--svg", str(target)]
    assert main([*argv, "--check"]) == 1
    assert target.read_bytes() == FIGURE.read_bytes()
    assert main(argv) == 0
    assert ">99.9</text>" in target.read_text(encoding="utf-8")
    assert main([*argv, "--check"]) == 0


def test_results_without_a_plotted_system_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    partial = copy.deepcopy(RESULTS)
    del partial["benchmarks"]["B"]["systems"]["clone"]
    with pytest.raises(figure.FigureError, match="benchmark B has no 'clone'"):
        figure.render(partial)
    document = tmp_path / "results.json"
    document.write_text(json.dumps(partial))
    target = tmp_path / "results.svg"
    assert main(["bench", "figure", "--json", str(document), "--svg", str(target)]) == 2
    assert "benchmark B has no 'clone'" in capsys.readouterr().err
    assert not target.exists()
