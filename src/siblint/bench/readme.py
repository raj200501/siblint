"""Keep the tables in ``README.md`` in step with the generated result files.

The README may only show numbers that a command in the repository produces.
Its tables therefore live between marker comments::

    <!-- generated:benchmark-a -->
    ...
    <!-- /generated:benchmark-a -->

and ``siblint bench readme`` rewrites what is between them from
``bench/results.json``, ``bench/perf.json`` and ``bench/calibration.json``.  A
test runs the same function and fails when the README is out of date.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from siblint.bench import calibrate as calibration_tables
from siblint.bench import perf as perf_tables
from siblint.bench.run import (
    render_main_table,
    render_operating_table,
    render_split_table,
)

__all__ = ["ReadmeError", "blocks", "sync"]

_BLOCK = re.compile(
    r"(?P<begin><!-- generated:(?P<name>[a-z0-9-]+) -->\n)(?P<body>.*?)"
    r"(?P<end><!-- /generated:(?P=name) -->)",
    re.DOTALL,
)


class ReadmeError(ValueError):
    """The README names a block that nothing generates."""


def blocks(
    results: Mapping[str, Any],
    perf: Mapping[str, Any] | None = None,
    calibration: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Every generated block, by name, as Markdown without a trailing newline."""
    env = results["environment"]
    fixtures = results["fixtures"]
    out = {
        "environment": "\n".join(
            [
                f"- Date: {env['date']}",
                f"- siblint {env['siblint']}, Python {env['python']}, {env['platform']}",
                f"- CPU: {env['cpu']} ({env['cores']} cores), {env['memory_gib']} GiB RAM, "
                f"{results['jobs']} worker process(es)",
                f"- Fixtures: digest `{fixtures['digest']}`",
            ]
        )
    }
    compared = [
        name
        for name in ("siblint", "grep", "clone")
        if name in next(iter(results["benchmarks"].values()))["systems"]
    ]
    for name, bench in results["benchmarks"].items():
        key = f"benchmark-{name.lower()}"
        out[key] = "\n".join(render_main_table(bench))
        out[f"{key}-threshold"] = "\n".join(render_operating_table(bench, results["threshold"]))
        out[f"{key}-languages"] = "\n".join(
            render_split_table(bench["by_language"], "language", compared)
        )
        out[f"{key}-categories"] = "\n".join(
            render_split_table(bench["by_category"], "edit category", compared)
        )
    if perf is not None:
        out["perf-environment"] = "\n".join(perf_tables.render_notes(dict(perf)))
        out["perf-index"] = "\n".join(perf_tables.render_index_table(dict(perf)))
        out["perf-check"] = "\n".join(perf_tables.render_check_table(dict(perf)))
    if calibration is not None:
        tables = calibration_tables
        out["calibration-summary"] = "\n".join(tables.render_summary(calibration))
        out["calibration-reliability"] = "\n".join(
            tables.render_reliability(calibration["pattern"]["held_out"])
        )
        out["calibration-sweep"] = "\n".join(tables.render_sweep(calibration["sweep"]["held_out"]))
        out["calibration-sweep-b"] = "\n".join(
            tables.render_sweep(calibration["sweep"]["benchmark_b"])
        )
    return out


def sync(text: str, generated: Mapping[str, str]) -> str:
    """``text`` with the body of every marked block replaced by its generated content."""

    def replace(found: re.Match[str]) -> str:
        name = found["name"]
        if name not in generated:
            raise ReadmeError(f"no generated block is called {name!r}")
        return f"{found['begin']}{generated[name]}\n{found['end']}"

    return _BLOCK.sub(replace, text)
