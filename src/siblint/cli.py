"""Command-line interface.

Exit status: 0 when no candidate reaches the confidence threshold, 1 when at
least one does, 2 for usage and internal errors.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from siblint import __version__
from siblint.api import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MIN_CONFIDENCE,
    Config,
    run,
    write_baseline,
)
from siblint.model import Candidate, Report
from siblint.report import FORMATS, render, render_explain

EXIT_CLEAN = 0
EXIT_CANDIDATES = 1
EXIT_ERROR = 2

_LAST_RUN = "last-run.json"


def _add_diff_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--repo",
        default=".",
        metavar="DIR",
        help="repository root, or a directory in it to check only that directory (default: .)",
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument(
        "--base", metavar="REF", help="compare the working tree with this git ref (default: HEAD)"
    )
    src.add_argument(
        "--patch", metavar="FILE", help="read a unified diff from FILE ('-' for standard input)"
    )


def _probability(text: str) -> float:
    """``--min-confidence``: a number from 0 to 1.

    A value above 1 would report nothing and let every check pass, which is
    what ``--min-confidence 50`` did before it was rejected.
    """
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not 0.0 <= value <= 1.0:
        hint = "; confidence is a probability, not a percentage" if value > 1.0 else ""
        raise argparse.ArgumentTypeError(f"{text} is not between 0 and 1{hint}")
    return value


def _count(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"{text} is negative")
    return value


def _add_engine_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--ring", type=_count, default=3, metavar="K", help="context ring depth (default 3)"
    )
    p.add_argument(
        "--strict", action="store_true", help="no loose matching: holes bind leaves only"
    )
    p.add_argument("--no-parity", action="store_true", help="skip the enumeration-parity analysis")
    p.add_argument("--no-index", action="store_true", help="scan every file; do not use .siblint/")
    p.add_argument("--baseline", metavar="FILE", help="baseline file of ignored candidate ids")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="siblint",
        description="Find sibling sites that a diff should have changed but did not.",
    )
    parser.add_argument("--version", action="version", version=f"siblint {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    check = sub.add_parser("check", help="report candidate sibling sites the diff did not touch")
    _add_diff_args(check)
    _add_engine_args(check)
    check.add_argument("--format", choices=FORMATS, default="text", help="output format")
    check.add_argument(
        "--min-confidence",
        type=_probability,
        default=DEFAULT_MIN_CONFIDENCE,
        metavar="X",
        help=f"report candidates with confidence >= X (default {DEFAULT_MIN_CONFIDENCE})",
    )
    check.add_argument(
        "--max-candidates",
        type=_count,
        default=DEFAULT_MAX_CANDIDATES,
        metavar="N",
        help=f"report at most N candidates, 0 for all (default {DEFAULT_MAX_CANDIDATES})",
    )
    check.add_argument("--no-patches", action="store_true", help="text format: omit the patches")
    check.add_argument(
        "--write-baseline",
        metavar="FILE",
        help="write the reported candidate ids to FILE and exit 0",
    )
    check.add_argument("--output", "-o", metavar="FILE", help="write the report to FILE")

    explain = sub.add_parser("explain", help="show why one candidate was reported")
    explain.add_argument("candidate_id", metavar="CANDIDATE_ID")
    _add_diff_args(explain)
    _add_engine_args(explain)

    apply = sub.add_parser("apply", help="apply the transplanted patch of one or more candidates")
    apply.add_argument("candidate_ids", nargs="+", metavar="CANDIDATE_ID")
    _add_diff_args(apply)
    _add_engine_args(apply)
    apply.add_argument("--dry-run", action="store_true", help="print the patches; change nothing")

    index = sub.add_parser("index", help="build or refresh the search index under .siblint/")
    index.add_argument("--repo", default=".", metavar="DIR", help="repository root (default: .)")
    index.add_argument("--rebuild", action="store_true", help="discard the existing index first")

    from siblint.bench.cli import add_parser as add_bench_parser

    add_bench_parser(sub)
    return parser


def _config(args: argparse.Namespace, *, only: Sequence[str] = ()) -> Config:
    """The run ``check`` does, or, given ids, the run that finds those candidates."""
    return Config(
        ring=max(0, args.ring),
        widen=not args.strict,
        parity=not args.no_parity,
        use_index=not args.no_index,
        baseline=args.baseline,
        min_confidence=0.0 if only else args.min_confidence,
        max_candidates=0 if only else args.max_candidates,
        only=tuple(only),
    )


def _state_dir(repo: str) -> Path:
    return Path(repo) / ".siblint"


def _remember(repo: str, args: argparse.Namespace) -> None:
    """Record which diff ``check`` looked at, so ``explain``/``apply`` can default to it."""
    if args.patch == "-":
        return
    try:
        directory = _state_dir(repo)
        directory.mkdir(exist_ok=True)
        ignore = directory / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n")
        patch = os.path.abspath(args.patch) if args.patch else None
        (directory / _LAST_RUN).write_text(json.dumps({"base": args.base, "patch": patch}) + "\n")
    except OSError:
        pass


def _recall(repo: str, args: argparse.Namespace) -> None:
    if args.base or args.patch:
        return
    try:
        data = json.loads((_state_dir(repo) / _LAST_RUN).read_text())
    except (OSError, ValueError):
        return
    if isinstance(data, dict):
        args.base = data.get("base")
        args.patch = data.get("patch")


def _run(args: argparse.Namespace, cfg: Config) -> Report:
    if args.patch:
        if args.patch == "-":
            data = sys.stdin.buffer.read()
        else:
            data = Path(args.patch).read_bytes()
        return run(args.repo, data, config=cfg)
    return run(args.repo, None, base=args.base or "HEAD", config=cfg)


def _cmd_check(args: argparse.Namespace) -> int:
    report = _run(args, _config(args))
    _remember(args.repo, args)
    if args.write_baseline:
        write_baseline(args.write_baseline, report.candidates)
        print(f"wrote {len(report.candidates)} candidate id(s) to {args.write_baseline}")
        return EXIT_CLEAN
    color = args.format == "text" and not args.output and sys.stdout.isatty()
    text = render(report, args.format, color=color, show_patches=not args.no_patches)
    if args.output:
        Path(args.output).write_text(text if text.endswith("\n") else text + "\n")
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return EXIT_CANDIDATES if report.candidates else EXIT_CLEAN


def _find(report: Report, wanted: Sequence[str]) -> tuple[list[Candidate], list[str]]:
    by_id = {c.id: c for c in report.candidates}
    found: list[Candidate] = []
    missing: list[str] = []
    for cid in wanted:
        hit = by_id.get(cid)
        if hit is None:
            prefix = [c for c in report.candidates if c.id.startswith(cid)]
            hit = prefix[0] if len(prefix) == 1 else None
        if hit is None:
            missing.append(cid)
        elif hit not in found:
            found.append(hit)
    return found, missing


def _cmd_explain(args: argparse.Namespace) -> int:
    _recall(args.repo, args)
    report = _run(args, _config(args, only=[args.candidate_id]))
    found, missing = _find(report, [args.candidate_id])
    if missing:
        print(f"siblint: error: no candidate {missing[0]} for this diff", file=sys.stderr)
        return EXIT_ERROR
    sys.stdout.write(render_explain(found[0], color=sys.stdout.isatty()))
    return EXIT_CLEAN


def _cmd_apply(args: argparse.Namespace) -> int:
    from siblint.diffio import apply_patch, parse_unified_diff

    _recall(args.repo, args)
    report = _run(args, _config(args, only=args.candidate_ids))
    found, missing = _find(report, args.candidate_ids)
    if missing:
        print(f"siblint: error: no candidate {', '.join(missing)} for this diff", file=sys.stderr)
        return EXIT_ERROR
    without = [c.id for c in found if not c.patch]
    if without:
        print(
            f"siblint: error: {', '.join(without)} has no patch (parity candidates never do)",
            file=sys.stderr,
        )
        return EXIT_ERROR
    by_path: dict[str, list[Candidate]] = {}
    for c in found:
        by_path.setdefault(c.location.path, []).append(c)
    for path, group in by_path.items():
        target = Path(args.repo) / path
        data = target.read_bytes()
        # Bottom-up, so earlier hunks keep their line numbers.
        for c in sorted(group, key=lambda c: -c.location.start_byte):
            assert c.patch is not None
            if args.dry_run:
                sys.stdout.write(c.patch)
                continue
            for file_patch in parse_unified_diff(c.patch):
                data = apply_patch(data, file_patch)
        if not args.dry_run:
            target.write_bytes(data)
            print(f"patched {path} ({len(group)} candidate(s))")
    return EXIT_CLEAN


def _cmd_index(args: argparse.Namespace) -> int:
    from siblint.search import Corpus

    directory = _state_dir(args.repo)
    if args.rebuild:
        for name in ("index.sqlite", "index.sqlite-wal", "index.sqlite-shm"):
            (directory / name).unlink(missing_ok=True)
    start = time.perf_counter()
    corpus = Corpus(args.repo, Config(), force_index=True)
    elapsed = time.perf_counter() - start
    if corpus.index is None:
        print("siblint: error: cannot write the index", file=sys.stderr)
        return EXIT_ERROR
    counts = corpus.index.counts()
    print(
        f"indexed {counts['files']} file(s), {counts['blobs']} distinct blob(s), "
        f"{counts['postings']} posting(s) in {elapsed:.2f}s "
        f"({corpus.index.parsed} parsed, {corpus.index.reused} unchanged, "
        f"{len(corpus.skipped)} skipped)"
    )
    return EXIT_CLEAN


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            return _cmd_check(args)
        if args.command == "explain":
            return _cmd_explain(args)
        if args.command == "apply":
            return _cmd_apply(args)
        if args.command == "index":
            return _cmd_index(args)
        if args.command == "bench":
            from siblint.bench.cli import main as bench_main

            return bench_main(args)
    except BrokenPipeError:
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("siblint: interrupted", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:
        if os.environ.get("SIBLINT_DEBUG"):
            raise
        print(f"siblint: error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
