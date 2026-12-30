"""``siblint bench calibrate``: fit the confidence model and measure how reliable it is.

``confidence`` is a logistic model over the ranking features of a candidate.
This module fits its coefficients on the candidates siblint reports on
benchmark A, labelled by whether the candidate is a site the commit's author
changed, and reports how well the predicted probabilities agree with what was
observed.

Three things keep the report honest:

* **Held-out projects.**  The reliability tables and the threshold sweep are
  cross-validated by project: the confidence of every candidate in them comes
  from a model fitted on the other projects only.  The shipped coefficients are
  fitted on all projects.
* **What the label is.**  A candidate is positive when a human changed that
  site *in the same commit*.  Real siblings that the commit left alone are
  negatives, so the fitted probability is that of "the author of this commit
  changed it too", a lower bound on "is a sibling".
* **Benchmark B is not used for fitting.**  It has one labelled site per case,
  which would teach the model that nearly everything is a negative.  Its
  candidates are scored with the fitted model and tabulated separately.

Enumeration-parity candidates are too few to fit a model on (they come from a
handful of cases), so their hand-set score is only rescaled by one factor: the
ratio of observed hits to the sum of scores.

The fit is plain L2-regularised logistic regression by Newton's method, written
out here so that it needs no dependency and gives the same coefficients on
every machine.
"""

from __future__ import annotations

import concurrent.futures
import math
import tempfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from siblint import api
from siblint.bench.corpus import Case, load_cases, materialize

__all__ = [
    "PATTERN_FEATURES",
    "THRESHOLDS",
    "calibrate",
    "collect",
    "fit",
    "model_document",
    "predict",
    "reliability",
    "render_markdown",
    "sweep",
]

#: The features of a pattern candidate that are known before its transplant.
PATTERN_FEATURES = (
    "focus_sim",
    "ring_sim",
    "bind_same",
    "bind_cover",
    "proximity",
    "exact_shape",
    "sig",
    "log_matches",
    "partial",
)
THRESHOLDS = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
L2 = 1.0  # ridge penalty on every coefficient but the bias
BINS = 10
PATTERN = "pattern"
PARITY = "parity"

#: What siblint used before any fit, kept as the point of comparison.
HAND_SET: dict[str, Any] = {
    "source": "hand-set",
    "weights": api.HAND_SET_WEIGHTS,
    "parity_scale": 1.0,
}

Task = dict[str, Any]
Weights = dict[str, float]


# -- collecting labelled candidates -------------------------------------------------


def _collect_case(args: tuple[Case, str]) -> list[Task]:
    """Every candidate siblint has for every task of one case, with the sites it hits."""
    case, fixtures = args
    out: list[Task] = []
    config = api.Config(use_index=False)  # no threshold, no limit
    with tempfile.TemporaryDirectory(prefix="siblint-calibrate-") as repo:
        materialize(case, fixtures, repo)
        for task in case.tasks:
            report = api.run(repo, task.patch, config=config)
            candidates = []
            for c in report.candidates:
                where = c.location
                hits = [
                    i
                    for i, gold in enumerate(task.golds)
                    if gold.hit_by(where.path, where.start_line, where.end_line)
                ]
                candidates.append(
                    {
                        "kind": c.analysis,
                        "score": c.features.get("score", c.confidence),
                        "features": dict(c.features),
                        "hits": hits,
                    }
                )
            out.append(
                {
                    "case": case.id,
                    "project": case.project,
                    "bench": case.bench,
                    "golds": len(task.golds),
                    "candidates": candidates,
                }
            )
    return out


def collect(
    fixtures: str,
    benches: Sequence[str] = ("A", "B"),
    *,
    jobs: int = 1,
    limit: int = 0,
    progress: Callable[[int, int], None] | None = None,
) -> list[Task]:
    """Run siblint on every task of the frozen cases and label its candidates."""
    work = []
    for bench in benches:
        cases = load_cases(fixtures, bench)
        work += [(case, fixtures) for case in (cases[:limit] if limit else cases)]
    tasks: list[Task] = []
    if jobs > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as pool:
            for done, result in enumerate(pool.map(_collect_case, work), 1):
                tasks += result
                if progress is not None:
                    progress(done, len(work))
    else:
        for done, item in enumerate(work, 1):
            tasks += _collect_case(item)
            if progress is not None:
                progress(done, len(work))
    return tasks


# -- the model ------------------------------------------------------------------------


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


def predict(weights: Mapping[str, float], features: Mapping[str, float]) -> float:
    z = weights.get("bias", 0.0)
    for name, w in weights.items():
        if name != "bias":
            z += w * features.get(name, 0.0)
    return _sigmoid(z)


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve ``a x = b`` by Gaussian elimination with partial pivoting."""
    n = len(b)
    m = [[*row, rhs] for row, rhs in zip(a, b, strict=True)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        m[col], m[pivot] = m[pivot], m[col]
        lead = m[col][col]
        for row in range(col + 1, n):
            factor = m[row][col] / lead
            if factor:
                for k in range(col, n + 1):
                    m[row][k] -= factor * m[col][k]
    x = [0.0] * n
    for row in range(n - 1, -1, -1):
        rest = 0.0
        for k in range(row + 1, n):
            rest += m[row][k] * x[k]
        x[row] = (m[row][n] - rest) / m[row][row]
    return x


def fit(
    examples: Sequence[tuple[Mapping[str, float], int]],
    features: Sequence[str] = PATTERN_FEATURES,
    *,
    l2: float = L2,
    iterations: int = 50,
) -> Weights:
    """Logistic regression of the label on ``features``; returns bias and weights.

    Newton's method on the penalised log-likelihood.  Every sum is accumulated
    in the order of the examples, so the result does not depend on the
    interpreter.
    """
    dim = len(features) + 1
    beta = [0.0] * dim
    if not examples:
        return {"bias": 0.0, **dict.fromkeys(features, 0.0)}
    xs = [[1.0, *(float(feats.get(f, 0.0)) for f in features)] for feats, _ in examples]
    ys = [float(label) for _, label in examples]
    for _ in range(iterations):
        grad = [0.0] * dim
        hess = [[0.0] * dim for _ in range(dim)]
        for x, y in zip(xs, ys, strict=True):
            z = 0.0
            for b, v in zip(beta, x, strict=True):
                z += b * v
            p = _sigmoid(z)
            err = p - y
            w = max(p * (1.0 - p), 1e-9)
            for i in range(dim):
                xi = x[i]
                if xi:
                    grad[i] += err * xi
                    row = hess[i]
                    wxi = w * xi
                    for j in range(dim):
                        row[j] += wxi * x[j]
        for i in range(1, dim):  # the bias is not penalised
            grad[i] += l2 * beta[i]
            hess[i][i] += l2
        step = _solve(hess, grad)
        beta = [b - s for b, s in zip(beta, step, strict=True)]
        if max(abs(s) for s in step) < 1e-10:
            break
    return {"bias": beta[0], **dict(zip(features, beta[1:], strict=True))}


def parity_scale(examples: Sequence[tuple[float, int]]) -> float:
    """The factor that makes the hand-set parity scores sum to the observed hits."""
    total = math.fsum(score for score, _ in examples)
    return sum(label for _, label in examples) / total if total else 1.0


def reliability(predictions: Sequence[float], labels: Sequence[int]) -> dict[str, Any]:
    """Predicted against observed frequency in ten equal-width bins, with summary scores."""
    bins = [{"n": 0, "predicted": 0.0, "observed": 0.0} for _ in range(BINS)]
    for p, y in zip(predictions, labels, strict=True):
        b = bins[min(BINS - 1, int(p * BINS))]
        b["n"] += 1
        b["predicted"] += p
        b["observed"] += y
    total = len(predictions)
    ece = 0.0
    for b in bins:
        if b["n"]:
            b["predicted"] /= b["n"]
            b["observed"] /= b["n"]
            ece += b["n"] / total * abs(b["predicted"] - b["observed"])
    brier = math.fsum((p - y) ** 2 for p, y in zip(predictions, labels, strict=True))
    base = sum(labels) / total if total else 0.0
    return {
        "n": total,
        "positives": int(sum(labels)),
        "base_rate": base,
        "ece": ece,
        "brier": brier / total if total else 0.0,
        "brier_of_base_rate": base * (1.0 - base),
        "bins": bins,
    }


# -- applying a model to the collected tasks ------------------------------------------


def _examples(tasks: Sequence[Task], kind: str) -> list[tuple[Mapping[str, float], int]]:
    return [
        (c["features"], 1 if c["hits"] else 0)
        for task in tasks
        for c in task["candidates"]
        if c["kind"] == kind
    ]


def _parity_examples(tasks: Sequence[Task]) -> list[tuple[float, int]]:
    return [
        (float(c["score"]), 1 if c["hits"] else 0)
        for task in tasks
        for c in task["candidates"]
        if c["kind"] == PARITY
    ]


def _model(tasks: Sequence[Task]) -> dict[str, Any]:
    return {
        "weights": fit(_examples(tasks, PATTERN)),
        "parity_scale": parity_scale(_parity_examples(tasks)),
    }


def score_tasks(tasks: Sequence[Task], model: Mapping[str, Any]) -> list[list[float]]:
    """The confidence ``model`` gives every candidate of every task."""
    out = []
    for task in tasks:
        row = []
        for c in task["candidates"]:
            if c["kind"] == PARITY:
                row.append(min(1.0, float(c["score"]) * model["parity_scale"]))
            else:
                row.append(predict(model["weights"], c["features"]))
        out.append(row)
    return out


def held_out_scores(tasks: Sequence[Task]) -> list[list[float]]:
    """Like :func:`score_tasks`, each project scored by a model fitted without it."""
    out: list[list[float]] = [[] for _ in tasks]
    for project in sorted({task["project"] for task in tasks}):
        model = _model([task for task in tasks if task["project"] != project])
        mine = [i for i, task in enumerate(tasks) if task["project"] == project]
        for i, row in zip(mine, score_tasks([tasks[i] for i in mine], model), strict=True):
            out[i] = row
    return out


def _flat(
    tasks: Sequence[Task], scores: Sequence[Sequence[float]], kind: str
) -> tuple[list[float], list[int]]:
    predictions: list[float] = []
    labels: list[int] = []
    for task, row in zip(tasks, scores, strict=True):
        for c, p in zip(task["candidates"], row, strict=True):
            if c["kind"] == kind:
                predictions.append(p)
                labels.append(1 if c["hits"] else 0)
    return predictions, labels


def sweep(
    tasks: Sequence[Task],
    scores: Sequence[Sequence[float]],
    thresholds: Sequence[float] = THRESHOLDS,
) -> list[dict[str, float]]:
    """What a reporting threshold costs and buys, scored as ``siblint bench run`` does.

    Per threshold: candidates reported per diff, the share of them that hit a
    site (a second candidate on a site already found is not counted), and the
    share of sites found, averaged per case and then over cases.
    """
    out = []
    for threshold in thresholds:
        reported = hits = 0
        by_case: dict[str, list[float]] = {}
        for task, row in zip(tasks, scores, strict=True):
            # Best first; ties keep the order of the report.
            chosen = sorted(
                ((p, i) for i, p in enumerate(row) if p >= threshold),
                key=lambda item: (-item[0], item[1]),
            )
            found: set[int] = set()
            for _, i in chosen:
                gold = task["candidates"][i]["hits"]
                fresh = [g for g in gold if g not in found]
                if gold and not fresh:
                    continue
                found.update(fresh)
                reported += 1
                hits += 1 if fresh else 0
            recall = len(found) / task["golds"] if task["golds"] else 0.0
            by_case.setdefault(task["case"], []).append(recall)
        per_case = [math.fsum(values) / len(values) for values in by_case.values()]
        out.append(
            {
                "threshold": threshold,
                "per_diff": reported / len(tasks) if tasks else 0.0,
                "precision": hits / reported if reported else 0.0,
                "recall": math.fsum(per_case) / len(per_case) if per_case else 0.0,
            }
        )
    return out


def calibrate(tasks: Sequence[Task], previous: Mapping[str, Any] = HAND_SET) -> dict[str, Any]:
    """Fit on benchmark A, measure on held-out projects and on benchmark B.

    ``previous`` is the model to compare with; its confidences are the
    "before" columns.
    """
    a = [task for task in tasks if task["bench"] == "A"]
    b = [task for task in tasks if task["bench"] == "B"]
    model = _model(a)
    old = {"weights": previous["weights"], "parity_scale": previous.get("parity_scale", 1.0)}
    before = score_tasks(a, old)
    held_out = held_out_scores(a)
    in_sample = score_tasks(a, model)
    on_b = score_tasks(b, model)
    return {
        "schema": "siblint-calibration/1",
        "l2": L2,
        "weights": model["weights"],
        "parity_scale": model["parity_scale"],
        "previous": {"source": previous.get("source", ""), **old},
        "projects": sorted({task["project"] for task in a}),
        "tasks": {"A": len(a), "B": len(b)},
        "parity_cases": len(
            {task["case"] for task in a if any(c["kind"] == PARITY for c in task["candidates"])}
        ),
        "pattern": {
            "before": reliability(*_flat(a, before, PATTERN)),
            "held_out": reliability(*_flat(a, held_out, PATTERN)),
            "in_sample": reliability(*_flat(a, in_sample, PATTERN)),
        },
        "parity": {
            "before": reliability(*_flat(a, before, PARITY)),
            "held_out": reliability(*_flat(a, held_out, PARITY)),
        },
        "benchmark_b": reliability(*_flat(b, on_b, PATTERN)),
        "sweep": {
            "before": sweep(a, before),
            "held_out": sweep(a, held_out),
            "benchmark_b": sweep(b, on_b),
            "benchmark_b_before": sweep(b, score_tasks(b, old)),
        },
    }


def model_document(report: Mapping[str, Any], fixtures_digest: str, date: str) -> dict[str, Any]:
    """The contents of ``siblint/calibration.json`` for a calibration report."""
    return {
        "note": (
            "Logistic model over the ranking features of a pattern candidate, and the "
            "factor applied to the hand-set score of a parity candidate. Fitted by "
            "`siblint bench calibrate`; see docs/DESIGN.md and bench/CALIBRATION.md."
        ),
        "source": f"fitted on benchmark A, fixtures {fixtures_digest}, {date}",
        "weights": {
            name: round(report["weights"][name], 4) for name in ("bias", *PATTERN_FEATURES)
        },
        "parity_scale": round(report["parity_scale"], 4),
    }


# -- rendering -------------------------------------------------------------------------


def _pct(value: float) -> str:
    return f"{100 * value:.1f}"


def render_reliability(table: Mapping[str, Any]) -> list[str]:
    lines = [
        "| confidence | candidates | mean confidence (%) | observed hit rate (%) |",
        "| --- | ---: | ---: | ---: |",
    ]
    for index, b in enumerate(table["bins"]):
        if not b["n"]:
            continue
        low, high = index / BINS, (index + 1) / BINS
        lines.append(
            f"| {low:.1f} to {high:.1f} | {b['n']} | {_pct(b['predicted'])} "
            f"| {_pct(b['observed'])} |"
        )
    return lines


def render_summary(report: Mapping[str, Any]) -> list[str]:
    lines = [
        "| candidates | model | number | hits | calibration error (%) | Brier score |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    rows = [
        ("pattern", "hand-set weights", report["pattern"]["before"]),
        ("pattern", "fitted, held-out projects", report["pattern"]["held_out"]),
        ("pattern", "fitted, in sample", report["pattern"]["in_sample"]),
        ("parity", "hand-set score", report["parity"]["before"]),
        ("parity", "rescaled, held-out projects", report["parity"]["held_out"]),
    ]
    for kind, title, table in rows:
        lines.append(
            f"| {kind} | {title} | {table['n']} | {table['positives']} | {_pct(table['ece'])} "
            f"| {table['brier']:.4f} |"
        )
    return lines


def render_sweep(rows: Sequence[Mapping[str, float]]) -> list[str]:
    lines = [
        "| confidence at least | candidates per diff | precision (%) | recall (%) |",
        "| --- | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {row['threshold']:.1f} | {row['per_diff']:.2f} | {_pct(row['precision'])} "
            f"| {_pct(row['recall'])} |"
        )
    return lines


def render_weights(report: Mapping[str, Any]) -> list[str]:
    lines = ["| feature | fitted | hand-set |", "| --- | ---: | ---: |"]
    before = report["previous"]["weights"]
    for name in ("bias", *PATTERN_FEATURES):  # a fixed order, whatever the document's
        old = f"{before[name]:+.2f}" if name in before else "not used"
        lines.append(f"| {name} | {report['weights'][name]:+.2f} | {old} |")
    lines.append(
        f"| parity score factor | {report['parity_scale']:.2f} "
        f"| {report['previous']['parity_scale']:.2f} |"
    )
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    env = report["environment"]
    pattern = report["pattern"]
    lines = [
        "# Confidence calibration",
        "",
        "Generated by `siblint bench calibrate`; do not edit by hand.",
        "",
        f"- Date: {env['date']}, siblint {env['siblint']}, fixtures digest `{env['fixtures']}`",
        f"- Fitted on every candidate siblint has for the {report['tasks']['A']} seeded runs of"
        f" benchmark A ({len(report['projects'])} projects), without a threshold or a limit",
        "- Held-out figures are cross-validated by project: every candidate is scored by a"
        " model fitted on the other projects",
        "- A candidate is a hit when the author of the commit changed that site in the same"
        " commit. A real sibling that the commit left alone counts as a miss, so a hit rate is"
        " a lower bound on how often such a candidate is a sibling.",
        "",
        "## Summary",
        "",
        *render_summary(report),
        "",
        "Calibration error is the mean distance between confidence and observed hit rate over"
        " ten bins, weighted by the size of the bin. The Brier score is the mean squared"
        " difference between confidence and outcome; always predicting the base rate scores"
        f" {pattern['held_out']['brier_of_base_rate']:.4f} on the pattern candidates and"
        f" {report['parity']['held_out']['brier_of_base_rate']:.4f} on the parity candidates.",
        "",
        "## Reliability of pattern candidates, held-out projects",
        "",
        *render_reliability(pattern["held_out"]),
        "",
        "## Reliability of pattern candidates with the hand-set weights",
        "",
        *render_reliability(pattern["before"]),
        "",
        "## Parity candidates",
        "",
        f"Parity candidates come from {report['parity_cases']} of the benchmark A cases, too"
        " few to fit a model on. Their hand-set score is multiplied by one factor, the ratio"
        " of hits to the sum of scores. Held-out projects:",
        "",
        *render_reliability(report["parity"]["held_out"]),
        "",
        "With the hand-set score as it was:",
        "",
        *render_reliability(report["parity"]["before"]),
        "",
        "## What a threshold costs and buys",
        "",
        "Benchmark A, held-out projects, scored as `siblint bench run` scores the default"
        " threshold (but without the limit of 50 candidates per diff):",
        "",
        *render_sweep(report["sweep"]["held_out"]),
        "",
        "The same with the hand-set weights:",
        "",
        *render_sweep(report["sweep"]["before"]),
        "",
        "## The fitted model on benchmark B",
        "",
        "Benchmark B has one labelled site per case, so nearly every candidate is a miss by"
        " construction and confidence is far above the observed rate. The tables are here to"
        " show that, not as a measure of calibration.",
        "",
        *render_reliability(report["benchmark_b"]),
        "",
        *render_sweep(report["sweep"]["benchmark_b"]),
        "",
        "Benchmark B with the hand-set weights:",
        "",
        *render_sweep(report["sweep"]["benchmark_b_before"]),
        "",
        "## Coefficients",
        "",
        *render_weights(report),
        "",
    ]
    return "\n".join(lines)
