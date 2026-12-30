"""The cut-off for patterns that match too many sites to be reported.

Confidence falls with the number of sites a pattern matches, and every other
feature is bounded, so past some count no match of the pattern can reach the
reporting threshold.  The search stops matching such a pattern.  These tests
hold that the cut-off is exact: it changes which files are read, never which
candidates are reported.
"""

from __future__ import annotations

import math
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import siblint
from conftest import RepoFactory, edit
from siblint import Config, api
from siblint.api import HAND_SET_WEIGHTS, match_limit, score

FIXTURES = Path(__file__).resolve().parent.parent / "bench" / "fixtures"

unit = st.floats(min_value=0.0, max_value=1.0, allow_nan=False)
weight = st.floats(min_value=-6.0, max_value=6.0, allow_nan=False)


@st.composite
def models(draw: st.DrawFn) -> dict[str, float]:
    names = ["bias", "focus_sim", "ring_sim", "bind_same", "bind_same_focus", "bind_cover"]
    names += ["proximity", "exact_shape", "sig", "partial"]
    out = {name: draw(weight) for name in names if draw(st.booleans())}
    out["log_matches"] = draw(st.floats(min_value=-4.0, max_value=1.0, allow_nan=False))
    return out


@st.composite
def matches(draw: st.DrawFn) -> dict[str, float]:
    cover = draw(unit)
    return {
        "focus_sim": draw(unit),
        "ring_sim": draw(unit),
        "bind_same": draw(st.floats(min_value=0.0, max_value=cover, allow_nan=False)),
        "bind_same_focus": draw(unit),
        "bind_cover": cover,
        "exact_shape": float(draw(st.booleans())),
        "proximity": draw(unit),
    }


@settings(max_examples=400, deadline=None)
@given(
    weights=models(),
    features=matches(),
    sig=st.integers(min_value=1, max_value=6),
    partial=st.booleans(),
    count=st.integers(min_value=1, max_value=10**7),
    threshold=st.floats(min_value=0.001, max_value=0.999, allow_nan=False),
)
def test_no_match_past_the_limit_reaches_the_threshold(
    weights: dict[str, float],
    features: dict[str, float],
    sig: int,
    partial: bool,
    count: int,
    threshold: float,
) -> None:
    limit = match_limit(weights, sig / 6.0, float(partial), threshold)
    features = {**features, "sig": sig / 6.0, "partial": float(partial)}
    features["log_matches"] = math.log10(count)
    if count > limit:
        assert score(features, weights) < threshold
    if weights["log_matches"] >= 0.0:
        assert limit == math.inf


def test_the_limit_of_the_shipped_model() -> None:
    weights = api._weights()
    whole = match_limit(weights, 1 / 6, 0.0, api.DEFAULT_MIN_CONFIDENCE)
    part = match_limit(weights, 1 / 6, 1.0, api.DEFAULT_MIN_CONFIDENCE)
    assert 1_000 < whole < 100_000
    assert 50 < part < whole
    # A larger signature and a lower threshold both allow more matches.
    assert match_limit(weights, 1.0, 0.0, api.DEFAULT_MIN_CONFIDENCE) > whole
    assert match_limit(weights, 1 / 6, 0.0, 0.05) > whole
    assert match_limit(weights, 1 / 6, 0.0, 0.9) < whole
    # A perfect match with exactly as many matches as the limit is still reported.
    best = {"focus_sim": 1.0, "ring_sim": 1.0, "bind_same": 1.0, "bind_cover": 1.0}
    best |= {"proximity": 1.0, "exact_shape": 0.0, "sig": 1 / 6, "partial": 0.0}
    at = {**best, "log_matches": math.log10(math.floor(whole))}
    past = {**best, "log_matches": math.log10(math.floor(whole) + 1)}
    assert score(at) >= api.DEFAULT_MIN_CONFIDENCE > score(past)


@pytest.mark.parametrize("threshold", [0.0, 1.0, -1.0, 2.0])
def test_no_limit_without_a_threshold_in_range(threshold: float) -> None:
    assert match_limit(api._weights(), 0.5, 0.0, threshold) == math.inf
    assert match_limit(HAND_SET_WEIGHTS, 0.5, 1.0, threshold) == math.inf


def _summary(report: siblint.Report) -> list[tuple[object, ...]]:
    return [
        (c.id, c.analysis, c.location.path, c.location.start_line, c.confidence, c.patch)
        for c in report.candidates
    ]


def _idiom_repo(make_repo: RepoFactory, files: int, lines: int) -> Path:
    """One distinctive sibling pair and a statement shape repeated everywhere."""
    params = ", ".join(f"step{i}" for i in range(lines))
    body = "".join(f"    total = total + step{i}\n" for i in range(lines))
    tree = {
        f"pkg{n % 7}/mod{n}.py": f"def run{n}(total, {params}):\n{body}    return total\n"
        for n in range(files)
    }
    tree["core/store.py"] = (
        "def drop(d, k, total, inc):\n    total = total + inc\n    del d[k]\n    return total\n\n\n"
        "def evict(d, k):\n    del d[k]\n"
    )
    return make_repo(tree)


def test_a_pattern_past_its_limit_is_no_longer_matched(make_repo: RepoFactory) -> None:
    """2,800 statements have the shape of one of the two edits.  At a threshold
    of 0.5 none of them can be reported once there are more than about 1,100,
    so the search stops matching that pattern, and stops reading files that
    only it could match (the index knows that the other edit cannot match
    there)."""
    repo = _idiom_repo(make_repo, files=70, lines=40)
    edit(repo, "core/store.py", "del d[k]", "d.pop(k, None)")
    edit(repo, "core/store.py", "total = total + inc", "total += inc")
    cfg = Config(min_confidence=0.5, max_candidates=50)

    cut = siblint.run(repo, config=cfg)
    assert [(c.location.path, c.location.start_line) for c in cut.candidates] == [
        ("core/store.py", 8)
    ]
    assert cut.stats["indexed"] == 1
    assert cut.stats["patterns_cut"] == 1
    assert cut.stats["files_parsed"] < 40

    full = siblint.run(repo, config=replace(cfg, cutoff=False))
    assert full.stats["patterns_cut"] == 0
    assert full.stats["files_parsed"] == 71
    assert full.stats["raw_matches"] > cut.stats["raw_matches"] > 1_100
    assert _summary(full) == _summary(cut)


def test_without_a_threshold_nothing_is_cut(make_repo: RepoFactory) -> None:
    repo = _idiom_repo(make_repo, files=70, lines=20)
    edit(repo, "core/store.py", "total = total + inc", "total += inc")
    report = siblint.run(repo, config=Config())
    assert report.stats["patterns_cut"] == 0
    assert report.stats["files_parsed"] == 70  # the edited file no longer has the shape
    assert len(report.candidates) == 70 * 20


@pytest.mark.parametrize("threshold", [0.2, 0.5, 0.9])
def test_the_cut_off_reports_what_a_full_search_reports(threshold: float, tmp_path: Path) -> None:
    """On real cases, at several thresholds: same candidates, same order, same
    confidence, same patch, whether or not hopeless patterns are cut off."""
    from siblint.bench.corpus import load_cases, materialize

    cfg = Config(min_confidence=threshold, max_candidates=50, use_index=False)
    cases = load_cases(FIXTURES, "A")[::16] + load_cases(FIXTURES, "B")[::11]
    assert len(cases) >= 20
    cut_patterns = 0
    for n, case in enumerate(cases):
        repo = tmp_path / f"case{n}"
        materialize(case, FIXTURES, repo)
        for task in case.tasks:
            cut = siblint.run(repo, task.patch, config=cfg)
            full = siblint.run(repo, task.patch, config=replace(cfg, cutoff=False))
            assert _summary(cut) == _summary(full), case.id
            assert full.stats["patterns_cut"] == 0
            cut_patterns += int(cut.stats["patterns_cut"])
    if threshold >= 0.5:
        assert cut_patterns > 0  # the comparison exercises the cut-off


def test_the_features_stay_in_the_ranges_the_limit_assumes(tmp_path: Path) -> None:
    """``match_limit`` is exact only while the features of a match lie in [0, 1]
    and no more holes are bound to the seed's text than are bound at all."""
    from siblint.bench.corpus import load_cases, materialize

    unit_features = ("focus_sim", "ring_sim", "bind_same", "bind_same_focus", "bind_cover")
    unit_features += ("exact_shape", "proximity", "sig", "partial")
    cases = load_cases(FIXTURES, "A")[5::40] + load_cases(FIXTURES, "B")[3::25]
    seen = 0
    for n, case in enumerate(cases):
        repo = tmp_path / f"case{n}"
        materialize(case, FIXTURES, repo)
        for task in case.tasks:
            for c in siblint.run(repo, task.patch, config=Config(use_index=False)).candidates:
                if c.analysis != "pattern":
                    continue
                seen += 1
                for name in unit_features:
                    assert 0.0 <= c.features[name] <= 1.0, (case.id, name)
                assert c.features["bind_same"] <= c.features["bind_cover"], case.id
                assert c.features["log_matches"] >= 0.0
    assert seen > 500


def _reported(report: siblint.Report) -> list[tuple[object, ...]]:
    return [(c.id, c.confidence, c.patch, c.location.start_line) for c in report.candidates]


def test_thresholds_and_limits_select_from_one_ranking(tmp_path: Path) -> None:
    """A threshold or a limit never changes a candidate: what a run with them
    reports is the head of what a run without them reports, with the same
    ids, confidences and patches.  (The run with a threshold cuts patterns
    off; the run without one cannot.)"""
    from siblint.bench.corpus import load_cases, materialize

    cases = load_cases(FIXTURES, "A")[7::40] + load_cases(FIXTURES, "B")[5::26]
    assert len(cases) >= 8
    for n, case in enumerate(cases):
        repo = tmp_path / f"case{n}"
        materialize(case, FIXTURES, repo)
        for task in case.tasks:
            everything = _reported(siblint.run(repo, task.patch, config=Config(use_index=False)))
            confidences = [entry[1] for entry in everything]
            assert confidences == sorted(confidences, reverse=True), case.id
            for threshold in (0.2, 0.5):
                cfg = Config(min_confidence=threshold, use_index=False)
                expected = [entry for entry in everything if entry[1] >= threshold]
                assert _reported(siblint.run(repo, task.patch, config=cfg)) == expected, case.id
            for limit in (1, 5):
                cfg = Config(max_candidates=limit, use_index=False)
                got = _reported(siblint.run(repo, task.patch, config=cfg))
                assert got == everything[:limit], case.id
