"""``siblint bench``: the benchmark subcommands."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_FIXTURES = "bench/fixtures"
DEFAULT_JSON = "bench/results.json"
DEFAULT_MARKDOWN = "bench/RESULTS.md"


def add_parser(sub: Any) -> None:
    bench = sub.add_parser("bench", help="run the offline benchmarks")
    commands = bench.add_subparsers(dest="bench_command", required=True, metavar="SUBCOMMAND")

    run = commands.add_parser(
        "run", help="evaluate siblint, its ablations and the baselines on the frozen cases"
    )
    run.add_argument("--fixtures", default=DEFAULT_FIXTURES, metavar="DIR")
    run.add_argument(
        "--bench", default="A,B", metavar="LIST", help="benchmarks to run (default: A,B)"
    )
    run.add_argument(
        "--systems", metavar="LIST", help="comma-separated systems to run (default: all)"
    )
    run.add_argument(
        "--limit", type=int, default=0, metavar="N", help="run only N cases per benchmark"
    )
    run.add_argument("--jobs", type=int, default=1, metavar="N", help="worker processes")
    run.add_argument("--json", default=DEFAULT_JSON, metavar="FILE", help="results document")
    run.add_argument("--markdown", default=DEFAULT_MARKDOWN, metavar="FILE", help="rendered tables")
    run.add_argument(
        "--dump", metavar="FILE", help="also write every siblint candidate with its label (JSONL)"
    )
    run.add_argument("--quiet", action="store_true", help="no progress on standard error")

    report = commands.add_parser("report", help="render a results document as Markdown")
    report.add_argument("--json", default=DEFAULT_JSON, metavar="FILE")
    report.add_argument("--markdown", metavar="FILE", help="write here instead of standard output")


def main(args: argparse.Namespace) -> int:
    from siblint.bench import run as runner

    if args.bench_command == "run":
        results = runner.run_all(
            args.fixtures,
            benches=[b.strip().upper() for b in args.bench.split(",") if b.strip()],
            systems=[s.strip() for s in args.systems.split(",")] if args.systems else None,
            limit=args.limit,
            jobs=args.jobs,
            dump=args.dump,
            progress=None if args.quiet else runner.stderr_progress,
        )
        runner.write_results(results, args.json, args.markdown)
        sys.stdout.write(runner.render_markdown(results))
        return 0
    if args.bench_command == "report":
        text = runner.render_markdown(json.loads(Path(args.json).read_text()))
        if args.markdown:
            Path(args.markdown).write_text(text)
        else:
            sys.stdout.write(text)
        return 0
    return 2
