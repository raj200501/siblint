# siblint

siblint is a deterministic pre-merge check. It takes a repository and a diff, and
reports the *sibling sites* the diff did not touch: other places that have the
code the diff rewrote, or that enumerate the same members as a construct the
diff extended. Every candidate comes with the evidence it was found on and,
where one can be built, the diff's own edit transplanted to that site as a
patch.

[Example](#example) · [Results](#results) · [Quickstart](#quickstart) ·
[How it works](#how-it-works) · [Limitations](#limitations)

## Example

A real case from `vuejs/core`. Commit `862edfd91a2c` changed a guard in
`processPropsDestructure`:

```diff
 export function processPropsDestructure(
   ctx: ScriptCompileContext,
   declId: ObjectPattern
 ) {
-  if (!ctx.options.propsDestructure) {
+  if (!ctx.options.propsDestructure && !ctx.options.reactivityTransform) {
     return
   }
```

The same guard in `transformDestructuredProps`, further down in the same file,
was left as it was. It was fixed two days later in a second commit,
`287bd999942e`. Run on the first commit alone, siblint reports that one site
and proposes the change the second commit made. Its report, with long lines
folded to 88 columns ([Quickstart](#quickstart) has the commands):

<!-- output:quickstart -->
```text
packages/compiler-sfc/src/script/definePropsDestructure.ts:106:7  SIB-85df4225ce07
    confidence 0.23  [pattern]
  possible missed sibling: has the same shape as code this diff rewrote at
      packages/compiler-sfc/src/script/definePropsDestructure.ts:30
    if (!ctx.options.propsDestructure) {
  because:
    - has the code shape the edit was applied to and lacks the edit's result
    - 7 of 13 holes bound, 4 to the same text as the seed
    - context ring similarity 0.69 (seed ring: if_statement > statement_block >
        function_declaration)
    - matched loosely: a hole bound a larger expression or the shapes differ
    - the pattern matches 15 site(s) in the searched files; transplanted edit parses
  bindings: $1: ctx -> ctx, $2: options -> options, $3: propsDestructure ->
      propsDestructure, $10: declId -> vueImportAliases, $11: ScriptCompileContext ->
      ScriptCompileContext, $12: ObjectPattern -> Record<string, string>*, $13:
      processPropsDestructure -> transformDestructuredProps
  seed: packages/compiler-sfc/src/script/definePropsDestructure.ts:30
  patch:
    --- a/packages/compiler-sfc/src/script/definePropsDestructure.ts
    +++ b/packages/compiler-sfc/src/script/definePropsDestructure.ts
    @@ -103,7 +103,7 @@
       ctx: ScriptCompileContext,
       vueImportAliases: Record<string, string>
     ) {
    -  if (!ctx.options.propsDestructure) {
    +  if (!ctx.options.propsDestructure && !ctx.options.reactivityTransform) {
         return
       }


1 candidate (1 pattern)
```
<!-- /output:quickstart -->

## Results

![Recall at 1, 5 and 10 of siblint, identifier grep and token-clone search on benchmarks A and B](docs/results.svg)

Benchmark A scores siblint on the other sites of commits that made one edit in
several places, benchmark B on the site that a later commit had to fix. The
figure is drawn from `bench/results.json` by `siblint bench figure`.
[Benchmarks](#benchmarks) has the tables, the ablations, how far the confidence
values can be trusted and where the baselines are ahead;
[Limitations](#limitations) says what the tool does not do, and
[`docs/PAPER.md`](docs/PAPER.md) has the method, the evaluation and the
related work as a technical report.

## The problem

A fix is often needed in more than one place: the defective expression was
copied into a second function, or a new enum member has to be handled by every
`switch` over that enum. A patch that fixes the site named in the bug report and
stops there passes review and the tests, because nothing in the diff shows what
is missing. The same thing is reported for patches written by coding agents;
Cognition's [FrontierCode 2.0 write-up](https://cognition.com/blog/frontier-code-2.0)
is one account of it.

## How it works

```mermaid
flowchart LR
    diff["diff"] --> parse["parse before<br/>and after"]
    parse --> script["edit<br/>script"]
    script --> gen["generalize<br/>to a pattern"]
    gen --> prune["prune files<br/>with the index"]
    prune --> match["structural<br/>match"]
    match --> transplant["transplant,<br/>re-parse"]
    transplant --> rank["rank"]
    parse --> parity["enumeration<br/>parity"]
    parity --> rank
    rank --> out["report"]
```

1. **Edit script.** Before and after of every changed file are parsed and
   matched node to node. Each edit is one replaced run of children under a
   matched parent, which covers updates, insertions, deletions and wraps with
   one mechanism. Edits that are parts of one change to one expression
   (`round(x, 2)` to `money(x)` is a new callee and a dropped argument) are
   treated as one.
2. **Generalization.** A diff hunk is a single example, so the before/after
   pair decides what matters. Nodes the edit deleted or rewrote are the defect
   signature and stay concrete. Identifiers and literals the edit left alone
   become typed holes; the same name is the same hole everywhere, so a match
   has to bind it consistently.
3. **Search.** An inverted index over hashed shape n-grams and signature tokens
   rules out files that cannot match. The index is keyed by content hash and
   refreshed incrementally; repositories with fewer than 64 source files are
   scanned without it. Exact structural matching then confirms each site and
   binds the holes. A pattern that turns out to match more sites than a
   reportable candidate can have is an idiom, and is not matched to the end.
4. **Transplant.** The after-side of the edit is instantiated with the site's
   own bindings, re-indented, spliced in and re-parsed. A candidate whose patch
   adds syntax errors, or changes nothing but layout, is dropped.
5. **Enumeration parity.** Independently of patterns: when the diff adds or
   removes a member of a `match`/`switch`, an `if`/`elif` chain over one
   subject, a mapping literal or an enum, other sites that enumerate the same
   family and lack the member are reported.
6. **Noise control.** Generated, vendored, minified and git-ignored files are
   not searched; sites the diff already covers are dropped; `siblint: ignore`
   comments and a baseline file hide accepted candidates.

`docs/DESIGN.md` has the reasoning behind each step and what was measured.

## Quickstart

Python 3.11 or newer and git. Installing fetches the tree-sitter grammar wheels;
after that siblint never uses the network.

```bash
git clone https://github.com/raj200501/siblint
```

```bash
cd siblint
```

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -e .
```

Unpack the Vue case above from the benchmark fixtures (ten files: the one both
commits changed and nine others from its directory, as they were before the
first commit, plus the first commit as a patch) and check it:

```bash
siblint bench case B-vuecore-862edfd91a-287bd99994-1 --to /tmp/vue-case
```

```bash
siblint check --repo /tmp/vue-case --patch /tmp/vue-case/seed.patch
```

This prints the report shown under [Example](#example); there, lines longer
than 88 characters are folded to fit the page. The exit status is 1 because a
candidate was reported. `examples/demo.sh` walks
through `check`, `explain` and `apply` on a small repository, including
candidates that are not siblings; it runs offline in about a second.

On your own repository:

```bash
siblint check
```

checks the uncommitted changes against `HEAD`, and

```bash
siblint check --base origin/main --format github
```

checks everything the working tree changed since `origin/main` and prints
GitHub Actions annotations.

## Usage

| command | what it does |
| --- | --- |
| `siblint check [--base REF \| --patch FILE] [--format text\|json\|sarif\|github] [--min-confidence X] [--max-candidates N]` | Report candidate sibling sites. Without `--patch` the diff is the working tree against `--base` (default `HEAD`); `--patch -` reads a unified diff from standard input. |
| `siblint explain CANDIDATE_ID` | Show one candidate in full: features, the seed edit, the pattern and replacement, bindings, evidence, patch. |
| `siblint apply CANDIDATE_ID...` | Apply the transplanted patches of the named candidates to the working tree (`--dry-run` prints them). |
| `siblint index` | Build or refresh the search index under `.siblint/`. `check` does this on its own; the command is for warming a cache. |
| `siblint bench run\|report\|case\|calibrate\|perf\|readme` | The offline benchmark, see below. |

Exit status: 0 when nothing is reported, 1 when at least one candidate is at or
above the threshold (`--min-confidence`, a probability from 0 to 1, default
0.2; see [Confidence](#confidence)), 2 for usage and internal errors. A
threshold outside that range is a usage error: `--min-confidence 50` would
otherwise report nothing and pass every diff.

`--repo DIR` (default: the current directory) names the repository root. It
may also be a directory inside a work tree: the check is then limited to that
directory, and paths, and with them candidate ids, are relative to it. Without
`--patch`, only changes below DIR are read; the paths in a patch file are
taken relative to DIR, and a file that is not there is reported as skipped.
Run from the root to check the whole repository.

Output formats: `text` for people, `json` following the versioned schema in
[`docs/SCHEMA.md`](docs/SCHEMA.md), `sarif` (2.1.0) for code-scanning upload and
`github` for workflow annotations. Candidate ids (`SIB-` and twelve hex digits)
are stable: they depend on the generalized edit, the path and the code of the
site, not on line numbers, thresholds or the order of the report.

Python API:

```python
import siblint

for candidate in siblint.check("path/to/repo", diff=None):  # None: working tree vs HEAD
    print(candidate.id, candidate.location.path, candidate.location.start_line,
          round(candidate.confidence, 2))
    print(candidate.patch)
```

`diff` may also be the text of a unified diff or the path of a patch file.
`siblint.check` returns a list of `siblint.Candidate`, best first. Text that
holds no diff (a mistyped path, a saved error page) raises
`siblint.PatchError`, and `siblint check --patch` exits with status 2 for it;
an empty patch is a diff without changes.

Suppressing a candidate: put `siblint: ignore` (or `siblint: ignore[SIB-...]`)
in a comment on the line or the line before it, `siblint: ignore-file` near the
top of a file, or list ids in `.siblint-baseline.json`
(`siblint check --write-baseline .siblint-baseline.json` writes the current
ones).

## Benchmarks

Both benchmarks are mined from the history of 22 permissively licensed projects
in the supported languages (`bench/manifest.json` lists the URLs and commit ids) and
frozen under `bench/fixtures`, so that they run offline. Only the files a case
needs are stored, at pinned commits, with license notices under
`bench/fixtures/THIRD_PARTY/`.

- **Benchmark A, multi-site fixes.** One commit applied the same generalized
  edit at several sites. The repository is put at the parent commit, siblint
  gets one site's hunk as the seed, and is scored on the other sites the human
  changed. Every site is the seed once.
- **Benchmark B, follow-up fixes.** A commit, and a later commit that applies
  the same generalized edit somewhere else. siblint gets the first commit and
  is scored on whether it flags the code the second commit had to fix.

The figure under [Results](#results) shows recall@k; the tables below have the
same numbers and the rest.

A prediction is a hit when its line range overlaps a site the human changed.
Everything else counts against precision, including real siblings the human
did not change in that commit. The baselines get the same inputs:
*identifier grep* ranks lines by the rarity-weighted identifiers they share
with the deleted lines of the seed, *token-clone search* ranks code windows by
similarity of their normalized token sequence to the seed's, without
anti-unification.

Regenerate everything below with:

```bash
siblint bench run
```

```bash
siblint bench readme
```

```bash
siblint bench figure
```

The first command writes `bench/results.json` and `bench/RESULTS.md` (six to
seven minutes on the machine below); the second copies the tables into this
file, and the third redraws `docs/results.svg`. The tables of
[`docs/PAPER.md`](docs/PAPER.md) are copies of the ones here, and a test fails
when they differ.
The tables here were produced on:

<!-- generated:environment -->
- Date: 2026-12-30
- siblint 0.1.0, Python 3.11.18, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39
- CPU: Intel(R) Xeon(R) Processor @ 2.10GHz (4 cores), 15.7 GiB RAM, 1 worker process(es)
- Fixtures: digest `b9569dac45825f19`
<!-- /generated:environment -->

### Benchmark A: multi-site fixes

242 cases, 672 seeded runs. recall@k is the share of the other sites found in
the top k candidates, averaged over cases; precision@k is the share of the top k
candidates that hit a site.

<!-- generated:benchmark-a -->
| system | recall@1 | recall@5 | recall@10 | precision@1 | precision@5 | precision@10 | MRR | median ms/diff | p95 ms/diff |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| siblint | 46.8 | 71.5 | 74.1 | 70.9 | 46.2 | 30.4 | 0.685 | 63 | 210 |
| siblint, no context ring | 34.6 | 58.7 | 62.4 | 50.8 | 32.7 | 21.6 | 0.530 | 65 | 222 |
| siblint, no consistent bindings | 46.9 | 71.9 | 74.6 | 71.3 | 46.9 | 31.1 | 0.688 | 63 | 204 |
| siblint, no transplant filter | 47.4 | 72.5 | 75.1 | 70.7 | 45.3 | 29.7 | 0.693 | 64 | 210 |
| siblint, no edit coalescing | 46.8 | 71.5 | 74.1 | 70.9 | 46.2 | 30.4 | 0.684 | 63 | 227 |
| siblint, hand-set weights | 46.6 | 72.1 | 74.5 | 70.9 | 46.3 | 30.3 | 0.686 | 63 | 222 |
| identifier grep | 33.0 | 70.4 | 79.5 | 48.1 | 29.2 | 18.9 | 0.574 | 6 | 14 |
| token-clone search | 28.7 | 62.4 | 71.8 | 47.3 | 28.3 | 17.5 | 0.533 | 12 | 29 |
<!-- /generated:benchmark-a -->

At the default reporting threshold:

<!-- generated:benchmark-a-threshold -->
| system (confidence >= 0.2) | candidates per diff | precision | recall |
| --- | ---: | ---: | ---: |
| siblint | 2.91 | 51.7 | 65.0 |
| siblint, no context ring | 2.86 | 45.6 | 57.4 |
| siblint, no consistent bindings | 2.96 | 52.5 | 65.5 |
| siblint, no transplant filter | 2.91 | 51.8 | 65.4 |
| siblint, no edit coalescing | 2.95 | 51.3 | 64.7 |
| siblint, hand-set weights | 11.68 | 16.8 | 77.1 |
<!-- /generated:benchmark-a-threshold -->

By language and by kind of edit (recall@10 and MRR, siblint and the baselines):

<!-- generated:benchmark-a-languages -->
| language | cases | siblint recall@10 | siblint MRR | identifier grep recall@10 | identifier grep MRR | token-clone search recall@10 | token-clone search MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| go | 59 | 71.6 | 0.642 | 78.0 | 0.525 | 75.1 | 0.510 |
| javascript | 35 | 80.0 | 0.645 | 82.9 | 0.546 | 61.0 | 0.406 |
| python | 61 | 81.6 | 0.813 | 83.8 | 0.626 | 75.9 | 0.608 |
| rust | 59 | 65.9 | 0.653 | 74.2 | 0.586 | 69.8 | 0.563 |
| typescript | 28 | 73.2 | 0.615 | 80.1 | 0.570 | 73.8 | 0.509 |
<!-- /generated:benchmark-a-languages -->

<!-- generated:benchmark-a-categories -->
| edit category | cases | siblint recall@10 | siblint MRR | identifier grep recall@10 | identifier grep MRR | token-clone search recall@10 | token-clone search MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| delete | 21 | 81.4 | 0.739 | 88.3 | 0.717 | 90.2 | 0.676 |
| insert | 94 | 58.5 | 0.494 | 65.7 | 0.404 | 63.7 | 0.432 |
| replace | 72 | 87.6 | 0.859 | 89.4 | 0.708 | 80.9 | 0.672 |
| update-identifier | 26 | 74.4 | 0.713 | 84.6 | 0.714 | 57.7 | 0.361 |
| update-literal | 14 | 95.2 | 0.964 | 92.3 | 0.677 | 88.1 | 0.626 |
| update-operator | 15 | 77.1 | 0.663 | 84.4 | 0.448 | 63.3 | 0.503 |
<!-- /generated:benchmark-a-categories -->

### Benchmark B: follow-up fixes

77 cases, one site each. recall@k is the share of cases whose site is in the top
k.

<!-- generated:benchmark-b -->
| system | recall@1 | recall@5 | recall@10 | precision@1 | precision@5 | precision@10 | MRR | median ms/diff | p95 ms/diff |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| siblint | 16.9 | 35.1 | 40.3 | 17.6 | 7.8 | 4.8 | 0.253 | 102 | 235 |
| siblint, no context ring | 16.9 | 27.3 | 28.6 | 17.3 | 5.9 | 3.2 | 0.219 | 96 | 261 |
| siblint, no consistent bindings | 16.9 | 35.1 | 40.3 | 17.6 | 7.8 | 4.8 | 0.253 | 97 | 229 |
| siblint, no transplant filter | 16.9 | 35.1 | 40.3 | 17.6 | 7.8 | 4.7 | 0.253 | 98 | 227 |
| siblint, no edit coalescing | 16.9 | 35.1 | 40.3 | 17.6 | 7.8 | 4.7 | 0.253 | 105 | 222 |
| siblint, hand-set weights | 18.2 | 37.7 | 40.3 | 18.9 | 8.4 | 4.8 | 0.259 | 99 | 238 |
| identifier grep | 7.8 | 18.2 | 24.7 | 7.9 | 3.7 | 2.5 | 0.141 | 9 | 15 |
| token-clone search | 9.1 | 20.8 | 27.3 | 9.2 | 4.2 | 2.8 | 0.142 | 35 | 164 |
<!-- /generated:benchmark-b -->

<!-- generated:benchmark-b-threshold -->
| system (confidence >= 0.2) | candidates per diff | precision | recall |
| --- | ---: | ---: | ---: |
| siblint | 2.91 | 10.3 | 29.9 |
| siblint, no context ring | 3.18 | 8.2 | 26.0 |
| siblint, no consistent bindings | 2.92 | 10.2 | 29.9 |
| siblint, no transplant filter | 2.92 | 10.2 | 29.9 |
| siblint, no edit coalescing | 2.94 | 10.2 | 29.9 |
| siblint, hand-set weights | 27.81 | 1.7 | 46.8 |
<!-- /generated:benchmark-b-threshold -->

<!-- generated:benchmark-b-languages -->
| language | cases | siblint recall@10 | siblint MRR | identifier grep recall@10 | identifier grep MRR | token-clone search recall@10 | token-clone search MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| go | 18 | 38.9 | 0.247 | 22.2 | 0.107 | 11.1 | 0.087 |
| javascript | 11 | 81.8 | 0.465 | 45.5 | 0.162 | 45.5 | 0.149 |
| python | 11 | 18.2 | 0.104 | 9.1 | 0.120 | 9.1 | 0.098 |
| rust | 23 | 26.1 | 0.212 | 8.7 | 0.067 | 26.1 | 0.169 |
| typescript | 14 | 50.0 | 0.279 | 50.0 | 0.309 | 50.0 | 0.197 |
<!-- /generated:benchmark-b-languages -->

### Reading the numbers

- **Against the baselines.** On benchmark A siblint puts a correct site first
  more often than either baseline (precision@1, MRR), and its top five are
  about as complete as grep's. Grep finds more of the sites within ten
  candidates: it matches on identifiers alone, so it also reaches sites whose
  syntax differs from the seed, at the price of ranking them among many lines
  that merely mention the same names. On benchmark B, where the humans missed
  the site too, siblint finds more of them than either baseline at every k.
- **Benchmark B is hard and its labels are noisy.** Most follow-up sites are
  not found. Precision on B is low by construction: there is one gold site per
  case, and every other candidate counts as wrong whether or not it is a real
  sibling. A hand audit of 44 mined cases (`bench/AUDIT.md`) judged 9 of 14
  sampled B cases to be genuine missed siblings and 5 to be coincidences, so a
  perfect tool would not score 100% on it.
- **Ablations.** Dropping the context ring costs the most on both benchmarks.
  Consistent (non-linear) bindings do not pay off on this corpus: without
  them the rank metrics are the same on B and marginally higher on A. The
  mechanism stays because it is what keeps a pattern from matching `f(a, b)`
  where the seed had `f(a, a)`, but these cases do not reward it. The
  transplant filter trades a little recall for a little precision among the
  first ten: it removes candidates, some of them true sites, whose patch
  siblint could not build. Edit coalescing changes the content of patches
  more than the ranking. The row with the hand-set weights is the model
  siblint had before its coefficients were fitted ([Confidence](#confidence)).
- **Weak spots.** Pure insertions are found less often than replacements.
  By language, Python does best on benchmark A and Rust has the lowest
  recall@10; benchmark B has too few cases per language to rank them. The
  tables by language and by edit kind show by how much.
- **What the labels are.** The corpus is mined by a script
  (`bench/mine.py`) from commits whose message looks like a fix. The audit
  found that the sampled benchmark A cases are all real sibling sets, but only
  about half of them are behaviour fixes; the rest are refactors, renames,
  typing and test-expectation updates applied at several sites.
- **In-sample ranking.** The ten coefficients of the confidence model and the
  factor for parity candidates were fitted on benchmark A (next section), so
  the ranking figures for siblint on benchmark A are in-sample for them.
  Benchmark B was not used for fitting.

### Confidence

`confidence` is a fitted probability: a logistic model over the ranking
features, with coefficients in `src/siblint/calibration.json`. It is fitted on
every candidate siblint has for the seeded runs of benchmark A, where a
candidate counts as a hit when the author of the commit changed that site in
the same commit. A real sibling that the commit left alone counts as a miss, so
a confidence is a lower bound on "this is a sibling". Regenerate with:

```bash
siblint bench calibrate
```

The figures below are cross-validated by project: every candidate is scored by
a model fitted on the other projects. Calibration error is the distance
between mean confidence and observed hit rate in ten bins of equal width,
averaged with each bin weighted by its size.

<!-- generated:calibration-summary -->
| candidates | model | number | hits | calibration error (%) | Brier score |
| --- | --- | ---: | ---: | ---: | ---: |
| pattern | hand-set weights | 44018 | 1533 | 12.3 | 0.0451 |
| pattern | fitted, held-out projects | 44018 | 1533 | 0.5 | 0.0203 |
| pattern | fitted, in sample | 44018 | 1533 | 0.7 | 0.0193 |
| parity | hand-set score | 432 | 112 | 62.0 | 0.5802 |
| parity | rescaled, held-out projects | 432 | 112 | 22.4 | 0.2148 |
<!-- /generated:calibration-summary -->

Reliability of pattern candidates on held-out projects:

<!-- generated:calibration-reliability -->
| confidence | candidates | mean confidence (%) | observed hit rate (%) |
| --- | ---: | ---: | ---: |
| 0.0 to 0.1 | 41601 | 1.0 | 1.1 |
| 0.1 to 0.2 | 732 | 14.6 | 17.2 |
| 0.2 to 0.3 | 364 | 25.2 | 35.4 |
| 0.3 to 0.4 | 239 | 34.6 | 38.1 |
| 0.4 to 0.5 | 141 | 45.0 | 58.9 |
| 0.5 to 0.6 | 115 | 55.2 | 45.2 |
| 0.6 to 0.7 | 98 | 65.1 | 74.5 |
| 0.7 to 0.8 | 136 | 73.6 | 64.7 |
| 0.8 to 0.9 | 292 | 85.2 | 68.8 |
| 0.9 to 1.0 | 300 | 94.4 | 84.0 |
<!-- /generated:calibration-reliability -->

What a reporting threshold costs and buys, benchmark A, held-out projects:

<!-- generated:calibration-sweep -->
| confidence at least | candidates per diff | precision (%) | recall (%) |
| --- | ---: | ---: | ---: |
| 0.1 | 4.07 | 40.2 | 70.0 |
| 0.2 | 2.90 | 50.2 | 64.9 |
| 0.3 | 2.27 | 53.8 | 57.7 |
| 0.4 | 1.52 | 67.4 | 51.1 |
| 0.5 | 1.33 | 69.3 | 47.1 |
| 0.6 | 1.17 | 73.0 | 42.9 |
| 0.7 | 1.03 | 72.9 | 37.9 |
| 0.8 | 0.83 | 75.1 | 33.5 |
| 0.9 | 0.40 | 82.2 | 22.3 |
<!-- /generated:calibration-sweep -->

The same on benchmark B, with the model fitted on benchmark A:

<!-- generated:calibration-sweep-b -->
| confidence at least | candidates per diff | precision (%) | recall (%) |
| --- | ---: | ---: | ---: |
| 0.1 | 7.51 | 5.2 | 39.0 |
| 0.2 | 2.91 | 10.3 | 29.9 |
| 0.3 | 1.66 | 11.7 | 19.5 |
| 0.4 | 1.36 | 12.4 | 16.9 |
| 0.5 | 0.87 | 16.4 | 14.3 |
| 0.6 | 0.70 | 20.4 | 14.3 |
| 0.7 | 0.58 | 20.0 | 11.7 |
| 0.8 | 0.44 | 11.8 | 5.2 |
| 0.9 | 0.17 | 23.1 | 3.9 |
<!-- /generated:calibration-sweep-b -->

How to read this:

- The model is well calibrated where most candidates are, below 0.2, and
  rougher above: single bins are off by ten points and more, too low between
  0.2 and 0.5 and too high from 0.7 up.
- `siblint check` reports from confidence 0.2 by default. The threshold was
  chosen from the two sweep tables: against the hand-set weights that came
  before, at their default of 0.5, it gives up about five points of recall on
  each benchmark and reports fewer candidates per diff at higher precision
  (`bench/CALIBRATION.md` has the hand-set tables, `docs/DESIGN.md` the
  reasoning). For a check that should fail a build only when it is probably
  right, use `--min-confidence 0.5`.
- Fitting made confidence a probability; it did not make the ranking better.
  The row "siblint, hand-set weights" in the benchmark tables scores with the
  weights that came before. On benchmark A its rank metrics are within a
  point of the fitted model's; on benchmark B, which the fit never saw, it
  has one more site at rank 1 and two more among the first five. Benchmark A
  teaches the model the siblings that authors find themselves, which look
  like the seed down to the names; the ones they miss look less alike.
- Enumeration-parity candidates come from too few benchmark cases to fit a
  model on. Their hand-set score is multiplied by one fitted factor, which
  puts them all near the same confidence; the summary table shows that this
  is no better than predicting the base rate.
- A `switch` that has every key of the changed enumeration, no `default` arm,
  and lacks the new member is therefore reported at 0.27, or 0.28 in the file
  of the change, below a loosely matched pattern candidate at 0.30. That order
  is the measured one. Of the 432 parity candidates on the benchmark, 349 have
  a hand-set score of 0.9 or more, which takes full or nearly full key
  overlap, and 100 of them (28.7%) are sites the fix changed. The others
  enumerate the same members and were left alone by the fix; the benchmark
  cannot tell whether they needed the new member. Pattern candidates reported
  between 0.3 and 0.4 were sites the fix changed at about the rate their
  confidence states (reliability table above). The parity figure rests on
  16 cases, so read it as "about one in four", and do not read the order
  among parity candidates as a ranking.
- The model is fitted on snapshots of at most 24 files. In a full repository a
  pattern has more matches, the `log_matches` feature is larger than anything
  the fit saw, and confidence is lower than on the benchmark. Calibration on
  whole repositories has not been measured.

### Performance

Index build time and check latency on three checkouts of different size
(Python, TypeScript, Rust). The checkouts are the mining clones
(`python bench/mine.py clone`); the table names the commit that was measured,
and a clone made later will be at a newer one:

```bash
siblint bench perf bench/.cache/repos/flask bench/.cache/repos/vuecore \
    bench/.cache/repos/cargo
```

<!-- generated:perf-environment -->
- 2026-12-30, siblint 0.1.0, Python 3.11.18, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39
- CPU: Intel(R) Xeon(R) Processor @ 2.10GHz (4 cores), 15.7 GiB RAM; one process
- a warm time is the median of 3 runs; the cold (no index on disk yet), no-cut-off and no-index times are one run; the files themselves are in the page cache
- times exclude interpreter start-up and grammar loading: `siblint --version` takes 71 ms here
<!-- /generated:perf-environment -->

<!-- generated:perf-index -->
| repository | commit | files | MiB | index build (s) | index refresh, nothing changed (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| flask | `49943b5a9441` | 83 | 0.6 | 0.34 | 4 |
| vuecore | `c1031d139e39` | 534 | 4.8 | 3.54 | 21 |
| cargo | `73d05cd19250` | 1264 | 10.5 | 6.24 | 61 |
<!-- /generated:perf-index -->

Check latency for the last commit (`HEAD~1`) and the last ten commits
(`HEAD~10`) as one diff. *Cold* is the first check after a clone, which builds
the index; *warm* is every later check; *no cut-off* is a warm check that
matches every pattern to the end; *no index* scans every file.

<!-- generated:perf-check -->
| repository | base | files changed | edits | candidates | cold (ms) | warm (ms) | warm, no cut-off (ms) | no index (ms) | patterns cut | files parsed, warm / no cut-off / no index |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| flask | HEAD~1 | 1 | 14 | 0 | 599 | 274 | 277 | 347 | 0 | 28 / 28 / 83 |
| flask | HEAD~10 | 18 | 42 | 17 | 1299 | 997 | 970 | 1013 | 0 | 83 / 83 / 83 |
| vuecore | HEAD~1 | 2 | 8 | 0 | 7277 | 5287 | 9276 | 3662 | 3 | 464 / 473 / 493 |
| vuecore | HEAD~10 | 19 | 74 | 7 | 12050 | 8268 | 35749 | 9361 | 21 | 493 / 493 / 493 |
| cargo | HEAD~1 | 1 | 2 | 0 | 8349 | 2243 | 6906 | 2305 | 2 | 353 / 1261 / 353 |
| cargo | HEAD~10 | 44 | 110 | 50 | 22756 | 16884 | 44704 | 20602 | 28 | 1365 / 1365 / 2522 |
<!-- /generated:perf-check -->

An edit to a common construct (an added statement, a changed call argument)
generalizes to a pattern that matches thousands of sites, and the index cannot
rule out files for it, because such a pattern requires nothing rare. These
patterns are cut: once a pattern has more matches than a candidate can have
and still reach the confidence threshold, it is not matched any further, and a
file that only cut patterns could match is not read. The report is the same
with and without the cut-off (the measurement fails otherwise); the *no
cut-off* column is what a check costs without it.

A check on a large checkout still takes seconds. Every file that a pattern
still in the running could match is parsed, and a diff of many edits has many
patterns. The index pays off for edits with a distinctive signature and costs
a few seconds once. Single timings vary between runs by tens of percent on
this machine; the table is one run of the command above.

A job that starts from a fresh clone and does not keep `.siblint/` between
runs pays the *cold* column every time. Either cache `.siblint/` (the index is
keyed by content hash, so a restored copy is refreshed, not rebuilt) or run
`siblint check --no-index`, which is the *no index* column and reports the
same candidates.

## Design decisions and trade-offs

- **One example, not two.** Anti-unification normally generalizes two
  examples. siblint has one edit, so it uses the edit itself as the second
  signal: what the edit rewrote is essential and stays concrete, what it left
  alone is incidental and becomes a hole. This gives precise patterns from a
  single hunk and misses siblings that spell the defect differently.
- **Syntax only.** No type information, no data flow, no build. A check works
  on any checkout, including one that does not compile, and needs nothing but
  the files; it is also why a candidate is a suggestion to look at, not a
  proven defect.
- **Patches are validated by parsing.** A transplant is kept if the patched
  file has no more syntax errors than before. It is not type-checked or run,
  and it does not add imports.
- **Deterministic.** The same repository and diff give the same report with
  the same ids. Nothing is sampled, nothing is learned at run time, and there
  is no network access.
- **Conservative noise control.** Generated, vendored and minified files are
  skipped by path and content heuristics; a shape that occurs very often is
  treated as an idiom and ranked down. Both cost recall in repositories that
  check in generated code or repeat one idiom on purpose.
- **Ranking is a small logistic model** over context similarity, binding
  agreement, path proximity and how common the pattern is, fitted on the
  benchmark. Transplant success is a filter, not a feature, so that confidence
  is known before the expensive step.

## Limitations

Siblings siblint cannot find:

- Sites that have the same defect in different syntax. A seed that replaces
  `del d[k]` matches other `del` statements, not `d.__delitem__(k)`; a seed
  that changes `<` matches `<`, not a negated `>=`.
- Sites that need the same fix for a semantic reason: the same bug through an
  alias, in a subclass override, or in a caller. There is no type or data-flow
  analysis.
- Sites in another language, in files it does not search (git-ignored,
  generated, vendored, minified, binary, larger than 1 MB), or in files that
  were added or deleted by the diff.
- Sites of an edit that is one of several unrelated edits in a hunk that the
  tree diff could not separate. Each edit is generalized on its own; several
  hunks are never merged into one pattern.
- Some sites of an edit made inside an expression that occurs twice in the
  changed function. The tree diff can then report the edit one or more levels
  above the changed token, and the pattern made from it is larger and more
  specific than it needs to be (`docs/DESIGN.md`, section 3).
- Enumeration sites that share fewer than two members with the changed one,
  or less than 60% of the smaller of the two member sets, or whose members are
  computed.

False positives to expect:

- Code that has the same shape and is correct as it is. The demo's
  `round(order.subtotal / 10)` counts loyalty points and is not a money
  amount; siblint cannot know.
- Idioms: a shape that repeats many times in a repository (test boilerplate,
  logging calls). They are ranked down, not removed.
- Candidates from parts of an edit, when no site matches the whole edit.
- Enumerations that leave a member out on purpose and have no default arm.

Patches:

- Parsed, not type-checked or executed. They can reference a name that is not
  in scope at the site, and they never add an import.
- When a name the edit introduces also occurs next to the seed and has no
  counterpart at the site, the patch uses the seed's name and says so.
- A patch takes the indentation of its site, and nested lines are translated
  between tabs and spaces. Between two files that indent by a different
  number of spaces, nested lines keep the seed's width.

Unapplied patches: `siblint check --patch` on a tree the patch has not been
applied to analyses the changed files as they are on disk; `siblint check` on
the working tree analyses them with the change in. The two usually give the
same candidates with the same confidence, and not always: close to the seed,
code can match in one tree and not in the other. `docs/DESIGN.md` (section 8)
has a measurement. The benchmarks run in the first mode.

Languages: Python, JavaScript, TypeScript (including TSX), Go and Rust. Code
inside Rust macro invocations is a token tree in the grammar, without expression
structure, which weakens matching there. Enumeration parity understands
`match`/`switch`, `if`/`elif` chains over one subject (equality, membership,
`isinstance`), mapping and object literals, and enum definitions.

Benchmark corpus: commits and repositories about security (vulnerabilities,
CVEs, exploits, sanitization, cryptography, malware) and biology or chemistry
projects were excluded from mining: by keyword on the commit message, by path,
and by the choice of projects. The numbers above say nothing about how siblint
does on security fixes. Other biases of the corpus (fix-like commit messages only,
22 projects, small edits) are listed in `bench/AUDIT.md`.

## How to add a language

A language is one `LanguageSpec` (see `src/siblint/langs/go.py`, 36 lines):

1. Add the grammar wheel (`tree-sitter-<language>`) to `dependencies` in
   `pyproject.toml`.
2. Create `src/siblint/langs/<language>.py` with a `SPECS` tuple: the file
   extensions, the grammar, and the node kinds that are identifiers, literals,
   atomic strings and scope boundaries. Print a parse of sample code with
   `tree-sitter` to find the kind names.
3. List the module in `_SPEC_MODULES` in `src/siblint/langs/__init__.py`.
4. Optional: an `enum_extractor` so that the parity analysis sees the
   language's `switch` statements and mapping literals (`src/siblint/parity.py`
   has the existing ones).
5. Add the language to the parametrized tests in `tests/test_langs.py` and
   `tests/test_hardening.py`, and mine cases for it by adding projects to
   `bench/mine.py`.

Diffing, generalization, matching, transplanting and ranking need no change.

## Development

```bash
pip install -e ".[dev]"
```

```bash
pytest && ruff check src tests bench examples && \
    ruff format --check src tests bench examples && mypy
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`CHANGELOG.md`](CHANGELOG.md).

## Roadmap

Not done yet:

- A larger benchmark corpus: more projects and more cases per language,
  above all for benchmark B.
- Measure calibration on whole repositories, and fit a model for
  enumeration-parity candidates once enough cases produce them.
- Build the index from the files a check parses anyway, so that the first
  check after a clone does not pay for a full index build.
- Analyse an unapplied patch against the files as they will be once it is
  applied, so that `check --patch` reports the same before and after the
  patch is applied.
- When a changed subtree has an identical twin in the same function, pair
  the copies by their ancestors and position, so that the edit is reported at
  the changed token and not one or more levels above it, where it makes a
  pattern that is more specific than it needs to be (`docs/DESIGN.md`,
  section 3).
- Validate a transplant with a parse from scratch where the file already has
  syntax errors: the incremental re-parse can count the errors of broken code
  differently (`docs/DESIGN.md`, section 6).
- Fold the long lines of the text report (paths, bindings) to the width of
  the terminal.
- A GitHub Action that comments candidates on pull requests.
- A fifth language adapter (Java or C).
- A self-test that plants sibling defects into clean code and measures
  detection.
- Merging several hunks that make the same edit into one, more general
  pattern.
- Translating the indentation of a transplant between files that indent by
  different numbers of spaces.

## License

MIT, see [`LICENSE`](LICENSE). The benchmark fixtures are excerpts of
third-party projects under their own licenses, see
`bench/fixtures/THIRD_PARTY/`.
