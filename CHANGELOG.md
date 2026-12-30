# Changelog

All notable changes to siblint are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-30

First release.

### Added

- `siblint check`: given a repository and a diff (working tree against a base
  ref, or a patch file), report ranked candidate sibling sites the diff did not
  touch, each with evidence and, where one can be built, a transplanted patch.
- Pattern analysis: tree-sitter parse of both sides of every changed file, a
  GumTree-style edit script with coalescing of the parts of one change,
  generalization of each edit from its single example (concrete defect
  signature, typed holes with consistent bindings, a context ring of enclosing
  ancestors), an inverted index of AST-shape n-grams under `.siblint/`, exact
  structural matching, and transplanting with a re-parse filter.
- Enumeration-parity analysis for `match`/`switch`, `if`/`elif` chains, mapping
  literals and enum definitions.
- Languages: Python, JavaScript, TypeScript and TSX, Go, Rust.
- Output formats `text`, `json` (schema 1.0, `docs/SCHEMA.md`), `sarif` and
  `github`; stable candidate ids; exit status 0, 1 or 2.
- `siblint explain`, `siblint apply`, `siblint index`.
- `--repo DIR` may be a directory inside a work tree, to check that directory
  only.
- A check that is wired up wrongly fails instead of passing: `--min-confidence`
  takes a probability from 0 to 1, so a percentage is a usage error, and a
  patch file that holds text but no diff is refused (exit status 2,
  `siblint.PatchError` from the Python API). An empty patch is a diff without
  changes.
- Transplanted patches take the indentation of their site, and nested lines
  are translated between tabs and spaces.
- Noise control: git-ignored, generated, vendored, minified, binary and very
  large files are not searched; `siblint: ignore` comments and a baseline file.
- Confidence is a logistic model fitted on the benchmark
  (`siblint bench calibrate`), with a reliability table cross-validated by
  project in `bench/CALIBRATION.md`. `siblint check` reports from confidence
  0.2 by default.
- The index is a cache: it is refreshed by content hash, so a restored copy
  in a fresh clone is not rebuilt, and an index file that is not a database
  is replaced.
- An exact cut-off for patterns that match too many sites to be reported at
  the confidence threshold: they are no longer matched to the end, and the
  report is unchanged (`bench/PERF.md` has check latency with and without).
- Python API: `siblint.check(repo, diff)`, with `siblint.PatchError` and
  `siblint.GitError` for input it cannot read.
- Offline benchmark (`siblint bench run`): 242 multi-site fixes and 77
  follow-up fixes mined from 22 projects, two baselines, five ablations;
  `siblint bench perf` for index and check latency; `bench/mine.py` to mine and
  freeze the corpus; a hand audit of 44 cases in `bench/AUDIT.md`.
- `siblint bench figure` draws `docs/results.svg`, the results figure of the
  README, from `bench/results.json`; a test fails when the file is stale.
- `docs/PAPER.md`, a technical report on the method and the evaluation. Its
  tables are copies of the README's generated tables, and a test fails when
  they differ.
- The README opens with one real case, the report siblint gives for it, and
  the results figure. Its code blocks fit 88 columns, and it says why a
  full-overlap enumeration-parity candidate is reported at 0.27 to 0.28.
- An offline demo under `examples/`.
- Tests: a plain `pytest` checks the same Hypothesis examples on every
  machine. `pytest -m hypothesis --hypothesis-profile=random`, also a CI job,
  draws new ones and prints the seed to repeat the run with.
- Tests: the property for a one-token change states what the tree diff
  guarantees, exactly one edit that is not a no-op and that replaces one node
  containing the changed token. The two twin cases, in which the edit is
  reported above the token, are pinned and described in `docs/DESIGN.md`.
- Tests: `tests/test_docs.py` checks every Markdown file against the
  repository: links, heading anchors, back-quoted paths, tables, and code
  blocks, whose lines must fit 88 columns.
