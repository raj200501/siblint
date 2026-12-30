"""``siblint bench perf``: index build time and check latency on real checkouts.

For every repository given, measured in this process:

* the index: a build from nothing ("cold") and a refresh when nothing has
  changed ("warm");
* a check of the diff between a base revision and the checkout, with the
  limits ``siblint check`` has by default, four ways: with no index on disk
  (the first check after a clone, which builds it), with the index up to date
  (every later check), with the index up to date but without the cut-off for
  patterns that match too many sites to be reported, and with the index
  switched off.  The four must report the same candidates.

The index is written to a temporary directory, never into the repository.
Timings exclude interpreter start-up and grammar loading, which the report
states separately, because they are the same for every repository.
"""

from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from siblint import api
from siblint.api import Config
from siblint.bench.run import environment
from siblint.search import INDEX_MIN_FILES, Corpus

__all__ = [
    "DEFAULT_BASES",
    "measure",
    "measure_all",
    "render_check_table",
    "render_index_table",
    "render_markdown",
    "render_notes",
    "startup_seconds",
    "write",
]

DEFAULT_BASES = ("HEAD~1", "HEAD~10")
REPEATS = 3
#: What ``siblint check`` does unless told otherwise.
CLI_LIMITS: dict[str, Any] = {
    "min_confidence": api.DEFAULT_MIN_CONFIDENCE,
    "max_candidates": api.DEFAULT_MAX_CANDIDATES,
}


def _git(repo: str, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, check=True, errors="replace"
    )
    return done.stdout.strip()


def _timed(action: Callable[[], Any]) -> tuple[float, Any]:
    start = time.perf_counter()
    value = action()
    return time.perf_counter() - start, value


def _best(action: Callable[[], Any], repeats: int) -> tuple[float, Any]:
    """The median time of ``repeats`` runs and the last result."""
    times = []
    value = None
    for _ in range(repeats):
        seconds, value = _timed(action)
        times.append(seconds)
    return statistics.median(times), value


def measure(
    repo: str | os.PathLike[str],
    bases: Sequence[str] = DEFAULT_BASES,
    *,
    repeats: int = REPEATS,
) -> dict[str, Any]:
    """Measure one checkout; see the module docstring for what is measured."""
    root = os.path.abspath(os.fspath(repo))
    scratch = tempfile.mkdtemp(prefix="siblint-perf-")
    try:
        index_dir = os.path.join(scratch, "index")
        cold_index, corpus = _timed(
            lambda: Corpus(root, Config(index_dir=index_dir), force_index=True)
        )
        assert corpus.index is not None, "cannot write the index"
        counts = corpus.index.counts()
        corpus.index.close()
        size = sum(f.size for f in corpus.files.values())
        languages = {lang: len(paths) for lang, paths in sorted(corpus.by_lang.items())}

        def refresh() -> None:
            again = Corpus(root, Config(index_dir=index_dir), force_index=True)
            assert again.index is not None
            again.index.close()

        warm_index, _ = _best(refresh, repeats)

        checks = [
            _check(root, base, os.path.join(scratch, f"check{number}"), repeats)
            for number, base in enumerate(bases)
        ]
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return {
        "name": os.path.basename(root),
        "commit": _git(root, "rev-parse", "HEAD"),
        "files": len(corpus.files),
        "bytes": size,
        "languages": languages,
        "index": {
            "blobs": counts["blobs"],
            "postings": counts["postings"],
            "seconds_cold": cold_index,
            "seconds_warm": warm_index,
        },
        "checks": checks,
    }


def _check(root: str, base: str, index_dir: str, repeats: int) -> dict[str, Any]:
    """One diff, checked with no index on disk, with a current index, and without one."""

    def indexed() -> Any:
        return api.run(root, base=base, config=Config(index_dir=index_dir, **CLI_LIMITS))

    def uncut() -> Any:
        config = Config(index_dir=index_dir, cutoff=False, **CLI_LIMITS)
        return api.run(root, base=base, config=config)

    def scanning() -> Any:
        return api.run(root, base=base, config=Config(use_index=False, **CLI_LIMITS))

    def reported(run: Any) -> list[tuple[str, float, str | None]]:
        return [(c.id, c.confidence, c.patch) for c in run.candidates]

    cold, report = _timed(indexed)
    warm, _ = _best(indexed, repeats)
    whole, full = _timed(uncut)
    scan, plain = _timed(scanning)
    assert reported(plain) == reported(report)
    assert reported(full) == reported(report)
    return {
        "base": base,
        "base_commit": _git(root, "rev-parse", base),
        "files_changed": len(_git(root, "diff", "--name-only", base, "--").splitlines()),
        "edits": int(report.stats.get("edits", 0)),
        "candidates": len(report.candidates),
        "indexed": bool(report.stats.get("indexed", 0)),
        "patterns_cut": int(report.stats.get("patterns_cut", 0)),
        "files_parsed_with_index": int(report.stats.get("files_parsed", 0)),
        "files_parsed_without_cutoff": int(full.stats.get("files_parsed", 0)),
        "files_parsed_without_index": int(plain.stats.get("files_parsed", 0)),
        "seconds_cold": cold,
        "seconds_warm": warm,
        "seconds_warm_no_cutoff": whole,
        "seconds_no_index": scan,
    }


def startup_seconds(repeats: int = 5) -> float:
    """Median wall time of ``siblint --version`` in a new interpreter."""
    times = []
    for _ in range(repeats):
        start = time.perf_counter()
        subprocess.run(
            [sys.executable, "-m", "siblint", "--version"], capture_output=True, check=True
        )
        times.append(time.perf_counter() - start)
    return statistics.median(times)


def measure_all(
    repos: Sequence[str], bases: Sequence[str], repeats: int = REPEATS
) -> dict[str, Any]:
    return {
        "schema": "siblint-perf/1",
        "environment": environment(),
        "index_min_files": INDEX_MIN_FILES,
        "repeats": repeats,
        "min_confidence": CLI_LIMITS["min_confidence"],
        "max_candidates": CLI_LIMITS["max_candidates"],
        "startup_seconds": startup_seconds(),
        "repositories": [measure(repo, bases, repeats=repeats) for repo in repos],
    }


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.0f}"


def render_notes(results: dict[str, Any]) -> list[str]:
    env = results["environment"]
    return [
        f"- {env['date']}, siblint {env['siblint']}, Python {env['python']}, {env['platform']}",
        f"- CPU: {env['cpu']} ({env['cores']} cores), {env['memory_gib']} GiB RAM; one process",
        f"- a warm time is the median of {results['repeats']} runs; the cold (no index on disk"
        " yet), no-cut-off and no-index times are one run; the files themselves are in the"
        " page cache",
        f"- times exclude interpreter start-up and grammar loading: `siblint --version` takes"
        f" {_ms(results['startup_seconds'])} ms here",
    ]


def render_index_table(results: dict[str, Any]) -> list[str]:
    lines = [
        "| repository | commit | files | MiB | index build (s) "
        "| index refresh, nothing changed (ms) |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for repo in results["repositories"]:
        index = repo["index"]
        lines.append(
            f"| {repo['name']} | `{repo['commit'][:12]}` | {repo['files']} "
            f"| {repo['bytes'] / 2**20:.1f} | {index['seconds_cold']:.2f} "
            f"| {_ms(index['seconds_warm'])} |"
        )
    return lines


def render_check_table(results: dict[str, Any]) -> list[str]:
    lines = [
        "| repository | base | files changed | edits | candidates | cold (ms) | warm (ms) "
        "| warm, no cut-off (ms) | no index (ms) | patterns cut "
        "| files parsed, warm / no cut-off / no index |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for repo in results["repositories"]:
        for check in repo["checks"]:
            lines.append(
                f"| {repo['name']} | {check['base']} | {check['files_changed']} | {check['edits']} "
                f"| {check['candidates']} | {_ms(check['seconds_cold'])} "
                f"| {_ms(check['seconds_warm'])} | {_ms(check['seconds_warm_no_cutoff'])} "
                f"| {_ms(check['seconds_no_index'])} | {check['patterns_cut']} "
                f"| {check['files_parsed_with_index']} / {check['files_parsed_without_cutoff']}"
                f" / {check['files_parsed_without_index']} |"
            )
    return lines


def render_markdown(results: dict[str, Any]) -> str:
    lines = [
        "# Performance",
        "",
        "Generated by `siblint bench perf`; do not edit by hand.",
        "",
        *render_notes(results),
        "",
        "## Index",
        "",
        *render_index_table(results),
        "",
        "Files are the source files of the supported languages that the walker keeps (not"
        " ignored, generated, vendored or over the size limit).",
        "",
        "## Check latency",
        "",
        "The diff is everything between the base revision and the checked-out commit, checked"
        " as `siblint check` does by default (confidence at least"
        f" {results.get('min_confidence', 0.5)}, at most {results.get('max_candidates', 50)}"
        " candidates).",
        "",
        *render_check_table(results),
        "",
        "*No cut-off* is a warm check that keeps matching every pattern to the end. A pattern"
        " is cut when it has more matches than any candidate could have and still reach the"
        " confidence threshold; the reported candidates are the same either way, and the"
        " measurement fails if they are not.",
        "",
        f"A repository with fewer than {results['index_min_files']} source files is scanned"
        " without an index, so its cold, warm and no-index times measure the same work.",
        "",
    ]
    return "\n".join(lines)


def write(results: dict[str, Any], json_path: str, markdown_path: str) -> None:
    import json

    Path(json_path).write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    Path(markdown_path).write_text(render_markdown(results))
