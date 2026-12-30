# Contributing

## Setup

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```

## Before you send a change

```bash
pytest
```

```bash
ruff check src tests bench examples && ruff format --check src tests bench examples
```

```bash
mypy && mypy --strict bench/mine.py
```

CI runs the same commands on Python 3.11 and 3.12, plus a twelve-case smoke run
of the benchmark and `examples/demo.sh`.

`pytest` checks the same examples on every machine: `tests/conftest.py` makes
Hypothesis derive them from the source of each test, in CI and outside it. A
second CI job, and this command, draw new examples for the property tests:

```bash
pytest -m hypothesis --hypothesis-profile=random
```

The run prints its seed at the end, and the seed repeats it:

```bash
pytest -m hypothesis --hypothesis-seed=12345
```

## What a change should look like

- **A bug fix starts with a failing test.** Put the smallest input that shows
  the bug into the test suite first, then fix it.
- **Property tests.** Ten test files hold Hypothesis properties, among them
  `tests/test_treediff.py`, `tests/test_tree.py`, `tests/test_diffio.py` and
  `tests/test_transplant.py`. When you touch the code under them, run them
  with new examples a few dozen times; a single run draws few of the awkward
  cases:

  ```bash
  for seed in $(seq 1 50); do
    pytest -q -m hypothesis --hypothesis-seed=$seed || break
  done
  ```

  On 30 December 2026 every property was run with 300 seeds, and the
  single-token property of `tests/test_treediff.py` with 330. The one
  counterexample found is the second twin case pinned in that file.

- **A property that fails with new examples is a finding.** The output names
  the failing example, and the seed reproduces it. Either the code is wrong
  or the property claims more than is true; both have happened here. Add the
  example to the property with `@example(...)`, so that every run checks it
  from then on, and where it shows something about the code, make it a test
  of its own next to the property.
- **Changes to matching, generalization, transplanting or ranking** move the
  benchmark. Re-run it and commit the result with the change:

  ```bash
  siblint bench run
  ```

  ```bash
  siblint bench readme
  ```

  ```bash
  siblint bench figure
  ```

  State the numbers before and after in the commit message. A change that
  makes a number worse is acceptable when it is the correct behaviour; say so.
- **Changes to the ranking features** also need a new fit. The candidates a
  run reports depend slightly on the installed model, so fit until the model
  reproduces itself: run the command below, and again while the file it
  writes still changes.

  ```bash
  siblint bench calibrate --model src/siblint/calibration.json
  ```
- **No number in the README by hand.** Tables live between `generated:`
  markers and come from `bench/results.json`, `bench/perf.json` and
  `bench/calibration.json`. Program
  output lives between `output:` markers and is checked by
  `tests/test_readme.py`.
- **Output formats are a contract.** A change to the JSON output needs an
  entry in `docs/SCHEMA.md` and, if it is not backwards compatible, a new
  schema version.
- **Design decisions** go into `docs/DESIGN.md`, including what did not work.
- **Markdown files are checked against the repository.** `tests/test_docs.py`
  fails on a link or heading anchor that does not resolve, on a back-quoted
  path that does not exist, and on a code block that is not closed, names no
  language or has a line wider than 88 characters, which GitHub would cut
  off. The tables of `docs/PAPER.md` are copies of the README's; copy a block
  again when `tests/test_paper.py` says that it differs.

## The benchmark corpus

`bench/mine.py` clones the projects, mines candidate cases, and freezes a seeded
sample into `bench/fixtures` (`clone`, `mine`, `stats`, `freeze`; `audit` prints
the sample that `bench/AUDIT.md` reviews). It does not import siblint.

- Add only projects under a permissive license, and add their license files to
  `bench/fixtures/THIRD_PARTY/`.
- The corpus is limited to ordinary correctness and behaviour fixes. Commits
  and repositories about security (vulnerabilities, CVEs, exploits,
  sanitization, cryptography, malware) and biology or chemistry projects are
  excluded; the miner enforces the commit rule by message and path before it
  reads a diff. Keep it that way.
- After the corpus changes, re-audit a sample by hand and update
  `bench/AUDIT.md`.

## Adding a language

See "How to add a language" in the README.

## Release checklist

From a fresh clone, in a new virtual environment:

1. Run the README quickstart exactly as written. The output of the last
   command must equal the block the README shows under "Example", in which
   lines longer than 88 characters are folded; `tests/test_readme.py` makes
   the same comparison.
2. `pip install -e ".[dev]"`, then the commands under "Before you send a
   change".
3. `siblint bench run --json /tmp/results.json --markdown /tmp/RESULTS.md` and
   compare with `bench/results.json`: every figure except the timings must be
   identical. Then `siblint bench readme --check` and
   `siblint bench figure --check`.
4. `siblint bench calibrate --json /tmp/calibration.json --markdown
   /tmp/CALIBRATION.md --model /tmp/model.json`: the weights in
   `/tmp/model.json` must equal those in `src/siblint/calibration.json`, and
   `/tmp/CALIBRATION.md` must equal `bench/CALIBRATION.md` except for its
   date.
5. `examples/demo.sh`.
6. `git status` must show a clean tree afterwards: no command above may leave
   files behind in the checkout.

## Commits

Small, self-contained commits on a linear history, with a message that says
what changed and why. The repository should pass its checks at every commit.
