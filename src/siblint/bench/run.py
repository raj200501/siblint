"""Run the benchmarks, aggregate the metrics and render the report."""

from __future__ import annotations

import concurrent.futures
import datetime
import functools
import hashlib
import json
import math
import os
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import siblint
from siblint import api
from siblint.bench import baselines
from siblint.bench.corpus import KS, Case, Prediction, label, load_cases, materialize, score

DEFAULT_THRESHOLD = api.DEFAULT_MIN_CONFIDENCE  # the CLI's default --min-confidence
TOP = 50  # predictions kept per task

Runner = Callable[[str, str], list[Prediction]]


@dataclass(frozen=True)
class System:
    name: str
    title: str
    run: Runner
    is_siblint: bool = False


def _siblint(config: api.Config) -> Runner:
    def run(repo: str, patch: str) -> list[Prediction]:
        report = api.run(repo, patch, config=config)
        return [
            Prediction(
                c.location.path,
                c.location.start_line,
                c.location.end_line,
                c.confidence,
                c.analysis,
                tuple(sorted(c.features.items())),
            )
            for c in report.candidates
        ]

    return run


def _baseline(func: Callable[..., list[Prediction]]) -> Runner:
    def run(repo: str, patch: str) -> list[Prediction]:
        return func(repo, patch, limit=TOP)

    return run


def _config(**changes: Any) -> api.Config:
    """The CLI's defaults, minus the index (the snapshots are tiny) and the threshold."""
    return api.Config(use_index=False, max_candidates=TOP, **changes)


SYSTEMS: tuple[System, ...] = (
    System("siblint", "siblint", _siblint(_config()), True),
    System(
        "no-ring",
        "siblint, no context ring",
        _siblint(_config(ring=0)),
        True,
    ),
    System(
        "no-consistent",
        "siblint, no consistent bindings",
        _siblint(_config(consistent=False)),
        True,
    ),
    System(
        "no-transplant-filter",
        "siblint, no transplant filter",
        _siblint(_config(transplant_filter=False)),
        True,
    ),
    System(
        "no-coalescing",
        "siblint, no edit coalescing",
        _siblint(_config(coalesce=False)),
        True,
    ),
    System(
        "hand-set",
        "siblint, hand-set weights",
        _siblint(_config(hand_set_weights=True)),
        True,
    ),
    System("grep", "identifier grep", _baseline(baselines.grep)),
    System("clone", "token-clone search", _baseline(baselines.clone)),
)
SYSTEM_BY_NAME = {s.name: s for s in SYSTEMS}


# -- running --------------------------------------------------------------------


def run_case(case: Case, fixtures: str, systems: Sequence[str], dump: bool) -> dict[str, Any]:
    """All tasks of one case under every system; returns JSON-able records."""
    runs: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="siblint-bench-") as repo:
        materialize(case, fixtures, repo)
        for task in case.tasks:
            for name in systems:
                system = SYSTEM_BY_NAME[name]
                started = time.perf_counter()
                predictions = system.run(repo, task.patch)[:TOP]
                seconds = time.perf_counter() - started
                result = score(predictions, task.golds)
                record: dict[str, Any] = {
                    "system": name,
                    "case": case.id,
                    "seed": task.seed_index,
                    "golds": result.golds,
                    "new_golds": list(result.new_golds),
                    "seconds": seconds,
                }
                if system.is_siblint:
                    flagged = [p for p in predictions if p.score >= DEFAULT_THRESHOLD]
                    at_default = score(flagged, task.golds)
                    record["flagged"] = len(at_default.new_golds)
                    record["flagged_hits"] = sum(1 for n in at_default.new_golds if n)
                    record["flagged_golds"] = sum(at_default.new_golds)
                    if dump and name == "siblint":
                        for pred, hit in zip(
                            predictions, label(predictions, task.golds), strict=True
                        ):
                            rows.append(
                                {
                                    "case": case.id,
                                    "project": case.project,
                                    "bench": case.bench,
                                    "kind": pred.kind,
                                    "confidence": pred.score,
                                    "label": int(hit),
                                    "features": dict(pred.features),
                                }
                            )
                runs.append(record)
    return {"case": case.id, "runs": runs, "rows": rows}


def _run_case(args: tuple[Case, str, tuple[str, ...], bool]) -> dict[str, Any]:
    return run_case(*args)


def run_benchmark(
    cases: Sequence[Case],
    fixtures: str,
    systems: Sequence[str],
    *,
    jobs: int = 1,
    dump: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run ``systems`` on ``cases``; returns (run records, candidate rows)."""
    work = [(case, fixtures, tuple(systems), dump) for case in cases]
    runs: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []

    def collect(done: int, result: dict[str, Any]) -> None:
        runs.extend(result["runs"])
        rows.extend(result["rows"])
        if progress is not None:
            progress(done, len(work))

    if jobs <= 1:
        for done, item in enumerate(work, 1):
            collect(done, _run_case(item))
    else:
        with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as pool:
            for done, result in enumerate(pool.map(_run_case, work), 1):
                collect(done, result)
    return runs, rows


# -- aggregation ------------------------------------------------------------------


def _mean(values: Iterable[float]) -> float:
    """The exactly rounded mean: the same on every interpreter and in every order."""
    items = list(values)
    return math.fsum(items) / len(items) if items else 0.0


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(q * (len(ordered) - 1)))]


def aggregate(runs: Sequence[dict[str, Any]], *, siblint: bool) -> dict[str, Any]:
    """Metrics of one system over its runs.

    Recall and MRR are averaged per case first and then over cases, so a fix
    with ten sites does not weigh ten times as much as one with two.
    Precision is pooled: of all predictions shown in the top k, the share that
    pointed at a site the human changed.
    """
    by_case: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        by_case.setdefault(run["case"], []).append(run)

    def macro(value: Callable[[dict[str, Any]], float]) -> float:
        return _mean(_mean(value(r) for r in group) for group in by_case.values())

    def recall(run: dict[str, Any], k: int) -> float:
        return sum(run["new_golds"][:k]) / run["golds"] if run["golds"] else 0.0

    def reciprocal(run: dict[str, Any]) -> float:
        for rank, n in enumerate(run["new_golds"], 1):
            if n:
                return 1.0 / rank
        return 0.0

    out: dict[str, Any] = {"cases": len(by_case), "tasks": len(runs)}
    for k in KS:
        shown = sum(min(k, len(r["new_golds"])) for r in runs)
        hits = sum(sum(1 for n in r["new_golds"][:k] if n) for r in runs)
        out[f"recall@{k}"] = macro(functools.partial(recall, k=k))
        out[f"precision@{k}"] = hits / shown if shown else 0.0
    out["mrr"] = macro(reciprocal)
    out["any_hit"] = macro(lambda r: 1.0 if any(r["new_golds"]) else 0.0)
    out["answered"] = _mean(1.0 if r["new_golds"] else 0.0 for r in runs)
    seconds = [r["seconds"] for r in runs]
    out["seconds_mean"] = _mean(seconds)
    out["seconds_median"] = statistics.median(seconds) if seconds else 0.0
    out["seconds_p95"] = _percentile(seconds, 0.95)
    if siblint:
        flagged = sum(r["flagged"] for r in runs)
        out["flagged_per_diff"] = flagged / len(runs) if runs else 0.0
        out["flagged_precision"] = (
            sum(r["flagged_hits"] for r in runs) / flagged if flagged else 0.0
        )
        out["flagged_recall"] = macro(
            lambda r: r["flagged_golds"] / r["golds"] if r["golds"] else 0.0
        )
    return out


def summarize(
    cases: Sequence[Case], runs: Sequence[dict[str, Any]], systems: Sequence[str]
) -> dict[str, Any]:
    """Aggregate one benchmark: overall, by language and by edit category."""
    case_by_id = {c.id: c for c in cases}

    def table(selected: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return {
            name: aggregate(
                [r for r in selected if r["system"] == name],
                siblint=SYSTEM_BY_NAME[name].is_siblint,
            )
            for name in systems
        }

    def split(key: Callable[[Case], str]) -> dict[str, Any]:
        groups: dict[str, list[dict[str, Any]]] = {}
        for run in runs:
            groups.setdefault(key(case_by_id[run["case"]]), []).append(run)
        return {name: table(group) for name, group in sorted(groups.items())}

    return {
        "cases": len(cases),
        "tasks": sum(len(c.tasks) for c in cases),
        "gold_sites_per_task": _mean(len(t.golds) for c in cases for t in c.tasks),
        "projects": sorted({c.project for c in cases}),
        "systems": table(runs),
        "by_language": split(lambda c: c.language),
        "by_category": split(lambda c: c.category),
    }


def environment() -> dict[str, Any]:
    cpu = platform.processor() or platform.machine()
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    memory = 0.0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal"):
                memory = round(int(line.split()[1]) / 1048576, 1)
                break
    except (OSError, ValueError):
        pass
    return {
        "date": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d"),
        "siblint": siblint.__version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpu": cpu,
        "cores": os.cpu_count() or 1,
        "memory_gib": memory,
    }


def fixture_digest(fixtures: str) -> str:
    """Digest of the case files, so results can be tied to the fixtures they came from."""
    digest = hashlib.sha256()
    for path in sorted(Path(fixtures, "cases").rglob("*.json")):
        digest.update(path.name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


def run_all(
    fixtures: str,
    *,
    benches: Sequence[str] = ("A", "B"),
    systems: Sequence[str] | None = None,
    limit: int = 0,
    jobs: int = 1,
    dump: str | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    """Run the requested benchmarks and return the results document."""
    names = list(systems) if systems else [s.name for s in SYSTEMS]
    unknown = [n for n in names if n not in SYSTEM_BY_NAME]
    if unknown:
        raise ValueError(f"unknown system(s): {', '.join(unknown)}")
    results: dict[str, Any] = {
        "schema": 1,
        "environment": environment(),
        "fixtures": {"digest": fixture_digest(fixtures), "limit": limit},
        "jobs": jobs,
        "threshold": DEFAULT_THRESHOLD,
        "benchmarks": {},
    }
    all_rows: list[dict[str, Any]] = []
    for bench in benches:
        cases = load_cases(fixtures, bench)
        if limit > 0:
            # An evenly spaced sample keeps every project represented.
            step = max(1, len(cases) // limit)
            cases = cases[::step][:limit]

        def report(done: int, total: int, bench: str = bench) -> None:
            if progress is not None:
                progress(bench, done, total)

        runs, rows = run_benchmark(
            cases, fixtures, names, jobs=jobs, dump=dump is not None, progress=report
        )
        all_rows.extend(rows)
        results["benchmarks"][bench] = summarize(cases, runs, names)
    if dump is not None:
        with open(dump, "w", encoding="utf-8") as handle:
            for row in all_rows:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
    return results


# -- rendering --------------------------------------------------------------------


def _pct(value: float) -> str:
    return f"{100.0 * value:.1f}"


def _ms(value: float) -> str:
    return f"{1000.0 * value:.0f}"


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |"]
    out.append("|" + "|".join(" --- " if i == 0 else " ---: " for i in range(len(header))) + "|")
    out.extend("| " + " | ".join(row) + " |" for row in rows)
    return out


def _title(name: str) -> str:
    return SYSTEM_BY_NAME[name].title if name in SYSTEM_BY_NAME else name


def _ordered(systems: dict[str, Any]) -> list[tuple[str, Any]]:
    """Systems in the order of ``SYSTEMS``, whatever order the document has."""
    rank = {system.name: i for i, system in enumerate(SYSTEMS)}
    return sorted(systems.items(), key=lambda item: (rank.get(item[0], len(rank)), item[0]))


def render_main_table(bench: dict[str, Any]) -> list[str]:
    header = ["system"]
    header += [f"recall@{k}" for k in KS] + [f"precision@{k}" for k in KS]
    header += ["MRR", "median ms/diff", "p95 ms/diff"]
    rows = []
    for name, m in _ordered(bench["systems"]):
        row = [_title(name)]
        row += [_pct(m[f"recall@{k}"]) for k in KS] + [_pct(m[f"precision@{k}"]) for k in KS]
        row += [f"{m['mrr']:.3f}", _ms(m["seconds_median"]), _ms(m["seconds_p95"])]
        rows.append(row)
    return _table(header, rows)


def render_operating_table(bench: dict[str, Any], threshold: float) -> list[str]:
    header = [
        f"system (confidence >= {threshold:g})",
        "candidates per diff",
        "precision",
        "recall",
    ]
    rows = [
        [
            _title(name),
            f"{m['flagged_per_diff']:.2f}",
            _pct(m["flagged_precision"]),
            _pct(m["flagged_recall"]),
        ]
        for name, m in _ordered(bench["systems"])
        if "flagged_per_diff" in m
    ]
    return _table(header, rows)


def render_split_table(split: dict[str, Any], what: str, systems: Sequence[str]) -> list[str]:
    header = [what, "cases"]
    for name in systems:
        header += [f"{_title(name)} recall@10", f"{_title(name)} MRR"]
    rows = []
    for key, table in split.items():
        row = [key, str(next(iter(table.values()))["cases"])]
        for name in systems:
            row += [_pct(table[name]["recall@10"]), f"{table[name]['mrr']:.3f}"]
        rows.append(row)
    return _table(header, rows)


def render_markdown(results: dict[str, Any]) -> str:
    """The whole results file, ``bench/RESULTS.md``."""
    env = results["environment"]
    lines = [
        "# Benchmark results",
        "",
        "Generated by `siblint bench run`; do not edit by hand.",
        "",
        f"- Date: {env['date']}",
        f"- siblint {env['siblint']}, Python {env['python']}, {env['platform']}",
        f"- CPU: {env['cpu']} ({env['cores']} cores), {env['memory_gib']} GiB RAM, "
        f"{results['jobs']} worker process(es)",
        f"- Fixtures: digest `{results['fixtures']['digest']}`"
        + (
            f", limited to {results['fixtures']['limit']} cases per benchmark"
            if results["fixtures"]["limit"]
            else ""
        ),
        "",
        "All percentages are over the frozen cases under `bench/fixtures`. A prediction",
        "counts as a hit when its line range overlaps a site the human changed; anything",
        "else counts against precision, including code that is a real sibling but was not",
        "changed in the commit.",
    ]
    compared = [
        n
        for n in ("siblint", "grep", "clone")
        if n in next(iter(results["benchmarks"].values()))["systems"]
    ]
    for name, bench in results["benchmarks"].items():
        lines += ["", f"## Benchmark {name}", ""]
        if name == "A":
            lines.append(
                f"Multi-site fixes: {bench['cases']} cases from {len(bench['projects'])} projects, "
                f"{bench['tasks']} seeded runs (every site is the seed once), "
                f"{bench['gold_sites_per_task']:.2f} sites to recover per run on average."
            )
        else:
            lines.append(
                f"Follow-up fixes: {bench['cases']} cases from {len(bench['projects'])} projects. "
                "The seed is the first commit; the one gold site is code a later commit had to "
                "fix the same way. recall@k is the share of cases whose site is in the top k."
            )
        lines += ["", *render_main_table(bench), ""]
        lines += render_operating_table(bench, results["threshold"])
        lines += ["", *render_split_table(bench["by_language"], "language", compared)]
        lines += ["", *render_split_table(bench["by_category"], "edit category", compared)]
    return "\n".join(lines) + "\n"


def write_results(
    results: dict[str, Any], json_path: str | None, markdown_path: str | None
) -> None:
    if json_path:
        Path(json_path).write_text(json.dumps(results, indent=1, sort_keys=True) + "\n")
    if markdown_path:
        Path(markdown_path).write_text(render_markdown(results))


def stderr_progress(bench: str, done: int, total: int) -> None:
    if done == total or done % 10 == 0:
        print(f"benchmark {bench}: {done}/{total} cases", file=sys.stderr, flush=True)
