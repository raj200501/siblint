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

    case = commands.add_parser(
        "case", help="unpack one frozen case: its files and the seed diff as seed.patch"
    )
    case.add_argument("case_id", metavar="CASE_ID", help="for example A-flask-329c32b916-1")
    case.add_argument("--to", required=True, metavar="DIR", help="directory to create")
    case.add_argument(
        "--seed", type=int, default=0, metavar="N", help="benchmark A: which site is the seed"
    )
    case.add_argument("--fixtures", default=DEFAULT_FIXTURES, metavar="DIR")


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
    if args.bench_command == "case":
        return _unpack(args)
    return 2


def _unpack(args: argparse.Namespace) -> int:
    from siblint.bench import corpus

    bench = args.case_id[:1].upper()
    try:
        cases = {case.id: case for case in corpus.load_cases(args.fixtures, bench)}
        if args.case_id not in cases:
            raise corpus.FixtureError(f"no case {args.case_id} under {args.fixtures}")
        case = cases[args.case_id]
        if not 0 <= args.seed < len(case.tasks):
            raise corpus.FixtureError(f"{case.id} has seeds 0 to {len(case.tasks) - 1}")
        dest = Path(args.to)
        if dest.exists() and any(dest.iterdir()):
            raise corpus.FixtureError(f"{dest} exists and is not empty")
        corpus.materialize(case, args.fixtures, dest)
    except corpus.FixtureError as exc:
        print(f"siblint: error: {exc}", file=sys.stderr)
        return 2
    task = case.tasks[args.seed]
    (dest / "seed.patch").write_text(task.patch, encoding="utf-8", errors="surrogateescape")
    print(f"{case.id}: {case.project}, {case.language}, {len(case.files)} file(s) in {dest}")
    print(f"seed diff: {dest / 'seed.patch'}")
    for gold in task.golds:
        lines = f"{gold.first}" if gold.first == gold.last else f"{gold.first}-{gold.last}"
        print(f"site to find: {gold.path}:{lines}")
    print(f"try: siblint check --repo {dest} --patch {dest / 'seed.patch'}")
    return 0
