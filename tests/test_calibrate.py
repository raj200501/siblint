"""Fitting the confidence model and measuring its reliability."""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from siblint import api
from siblint.bench import calibrate
from siblint.cli import main

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = str(ROOT / "bench" / "fixtures")


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-z))


def test_fit_recovers_the_model_that_generated_the_labels() -> None:
    rng = random.Random(7)
    truth = {"bias": -1.0, "a": 2.5, "b": -1.5}
    examples = []
    for _ in range(6000):
        feats = {"a": rng.random(), "b": rng.random()}
        p = _sigmoid(truth["bias"] + truth["a"] * feats["a"] + truth["b"] * feats["b"])
        examples.append((feats, 1 if rng.random() < p else 0))
    got = calibrate.fit(examples, ("a", "b"), l2=1e-6)
    for name, value in truth.items():
        assert got[name] == pytest.approx(value, abs=0.25), name
    # and its predictions are calibrated on the data it was fitted on
    table = calibrate.reliability(
        [calibrate.predict(got, feats) for feats, _ in examples], [y for _, y in examples]
    )
    assert table["ece"] < 0.03


def test_fit_is_at_a_stationary_point_of_the_penalised_likelihood() -> None:
    rng = random.Random(3)
    examples = [({"a": rng.random(), "b": rng.random()}, rng.randrange(2)) for _ in range(400)]
    weights = calibrate.fit(examples, ("a", "b"), l2=2.0)
    for name in ("bias", "a", "b"):
        gradient = 0.0
        for feats, label in examples:
            x = 1.0 if name == "bias" else feats[name]
            gradient += (calibrate.predict(weights, feats) - label) * x
        if name != "bias":
            gradient += 2.0 * weights[name]
        assert abs(gradient) < 1e-6, name


def test_fit_handles_no_examples_one_class_and_constant_features() -> None:
    assert calibrate.fit([], ("a",)) == {"bias": 0.0, "a": 0.0}
    only_misses = calibrate.fit([({"a": 0.5}, 0)] * 20, ("a",))
    assert calibrate.predict(only_misses, {"a": 0.5}) < 0.01
    constant = calibrate.fit([({"a": 1.0}, 1), ({"a": 1.0}, 0)] * 30, ("a",))
    assert calibrate.predict(constant, {"a": 1.0}) == pytest.approx(0.5, abs=1e-6)


def test_predict_is_the_scorer_siblint_uses() -> None:
    weights = api._weights()
    feats = {name: 0.5 for name in weights if name != "bias"}
    assert calibrate.predict(weights, feats) == pytest.approx(api.score(feats))


def test_reliability_bins_predictions_and_scores_them() -> None:
    table = calibrate.reliability([0.05, 0.15, 0.95, 1.0], [0, 1, 1, 1])
    assert table["n"] == 4
    assert table["positives"] == 3
    assert [b["n"] for b in table["bins"]] == [1, 1, 0, 0, 0, 0, 0, 0, 0, 2]
    assert table["bins"][9]["predicted"] == pytest.approx(0.975)
    assert table["bins"][9]["observed"] == 1.0
    assert table["brier"] == pytest.approx((0.05**2 + 0.85**2 + 0.05**2 + 0.0) / 4)
    assert table["ece"] == pytest.approx((0.05 + 0.85 + 2 * 0.025) / 4)
    assert table["brier_of_base_rate"] == pytest.approx(0.75 * 0.25)
    assert calibrate.reliability([], [])["n"] == 0


@settings(max_examples=60, deadline=None)
@given(st.lists(st.tuples(st.floats(0, 1), st.integers(0, 1)), min_size=1, max_size=60))
def test_reliability_is_consistent(pairs: list[tuple[float, int]]) -> None:
    predictions = [p for p, _ in pairs]
    labels = [y for _, y in pairs]
    table = calibrate.reliability(predictions, labels)
    assert sum(b["n"] for b in table["bins"]) == len(pairs)
    assert 0.0 <= table["ece"] <= 1.0
    assert 0.0 <= table["brier"] <= 1.0
    hits = sum(b["observed"] * b["n"] for b in table["bins"])
    assert hits == pytest.approx(sum(labels))


def test_parity_scale_makes_the_scores_sum_to_the_hits() -> None:
    examples = [(0.9, 1), (0.9, 0), (0.5, 0), (0.7, 0)]
    scale = calibrate.parity_scale(examples)
    assert sum(score * scale for score, _ in examples) == pytest.approx(1.0)
    assert calibrate.parity_scale([]) == 1.0


def _task(case: str, golds: int, candidates: list[tuple[float, list[int]]]) -> dict[str, object]:
    return {
        "case": case,
        "project": case,
        "bench": "A",
        "golds": golds,
        "candidates": [
            {"kind": "pattern", "score": 0.0, "features": {}, "hits": hits}
            for _, hits in candidates
        ],
    }


def test_sweep_counts_as_the_benchmark_does() -> None:
    one = [(0.9, [0]), (0.8, [0]), (0.6, []), (0.3, [1])]  # the second repeats a found site
    two = [(0.7, []), (0.2, [0])]
    tasks = [_task("x", 2, one), _task("y", 1, two)]
    scores = [[p for p, _ in one], [p for p, _ in two]]
    rows = {row["threshold"]: row for row in calibrate.sweep(tasks, scores, (0.1, 0.5, 0.95))}
    # everything: x reports 3 (the repeat is not counted) with 2 hits, y reports 2 with 1 hit
    assert rows[0.1]["per_diff"] == 5 / 2
    assert rows[0.1]["precision"] == 3 / 5
    assert rows[0.1]["recall"] == 1.0
    # at 0.5: x reports the first and the third, y the first
    assert rows[0.5]["per_diff"] == 3 / 2
    assert rows[0.5]["precision"] == 1 / 3
    assert rows[0.5]["recall"] == (0.5 + 0.0) / 2
    assert rows[0.95] == {"threshold": 0.95, "per_diff": 0.0, "precision": 0.0, "recall": 0.0}


def test_held_out_scores_never_use_the_project_they_score() -> None:
    def task(project: str, feature: float, hit: bool) -> dict[str, object]:
        return {
            "case": project,
            "project": project,
            "bench": "A",
            "golds": 1,
            "candidates": [
                {
                    "kind": "pattern",
                    "score": 0.0,
                    "features": {"ring_sim": feature},
                    "hits": [0] if hit else [],
                }
            ],
        }

    # In project p a high feature means a hit; in q and r it means a miss.
    tasks = [task("p", 1.0, True), task("p", 0.0, False)] * 20
    tasks += [task("q", 1.0, False), task("q", 0.0, True)] * 20
    tasks += [task("r", 1.0, False), task("r", 0.0, True)] * 20
    held_out = calibrate.held_out_scores(tasks)
    assert held_out[0][0] < 0.2  # p's hit, judged by q and r, looks like a miss
    assert held_out[1][0] > 0.8
    in_sample = calibrate.score_tasks(tasks, calibrate._model(tasks))
    assert in_sample[0][0] > held_out[0][0]


def test_collect_labels_every_candidate_of_a_case() -> None:
    tasks = calibrate.collect(FIXTURES, ("A",), limit=3)
    assert {task["bench"] for task in tasks} == {"A"}
    assert len({task["case"] for task in tasks}) == 3
    assert any(c["hits"] for task in tasks for c in task["candidates"])
    for task in tasks:
        for c in task["candidates"]:
            assert c["kind"] in ("pattern", "parity")
            assert all(0 <= g < task["golds"] for g in c["hits"])
            if c["kind"] == "pattern":
                assert set(calibrate.PATTERN_FEATURES) <= set(c["features"])
    assert calibrate.collect(FIXTURES, ("A",), limit=3, jobs=2) == tasks


def test_calibrate_command_writes_report_and_model(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report, markdown, model = (tmp_path / name for name in ("c.json", "C.md", "model.json"))
    argv = ["bench", "calibrate", "--fixtures", FIXTURES, "--limit", "4", "--quiet"]
    argv += ["--json", str(report), "--markdown", str(markdown), "--model", str(model)]
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert out == markdown.read_text()
    assert "## Reliability of pattern candidates, held-out projects" in out
    data = json.loads(report.read_text())
    assert data["schema"] == "siblint-calibration/1"
    assert data["environment"]["limit"] == 4
    assert set(data["weights"]) == {"bias", *calibrate.PATTERN_FEATURES}
    assert calibrate.render_markdown(data) == out
    fitted = json.loads(model.read_text())
    assert set(fitted) == {"note", "source", "weights", "parity_scale"}
    assert fitted["weights"] == {k: round(v, 4) for k, v in data["weights"].items()}


def test_shipped_model_is_the_one_the_report_describes() -> None:
    """``bench/calibration.json`` is the fit; ``siblint/calibration.json`` is what runs."""
    report = json.loads((ROOT / "bench" / "calibration.json").read_text())
    shipped = json.loads((ROOT / "src" / "siblint" / "calibration.json").read_text())
    assert shipped["weights"] == {k: round(v, 4) for k, v in report["weights"].items()}
    assert shipped["parity_scale"] == round(report["parity_scale"], 4)
    assert (ROOT / "bench" / "CALIBRATION.md").read_text() == calibrate.render_markdown(report)
    assert report["environment"]["limit"] == 0
