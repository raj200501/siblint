# Design notes

This file records the engineering decisions behind siblint and the reasons
for them. It is the place to look before changing the matcher.

## 1. Pipeline

```text
diff ──► before/after trees ──► edit script ──► generalized patterns
                                                      │
repository files ──► index (shortlist) ──► structural matcher ──► transplant
                                                      │                │
                                                      └──► ranking ◄───┘ ──► report
```

Module map (`src/siblint/`):

| module | role |
| --- | --- |
| `langs/` | language adapters: one `LanguageSpec` per grammar |
| `tree.py` | `FlatTree`, the normalized AST all later stages use |
| `treediff.py` | GumTree-style matching and the edit script |
| `pattern.py` | generalization of one edit into a pattern + template |
| `match.py` | structural matching with hole binding |
| `transplant.py` | instantiating the edit at a match and re-parsing |
| `search.py` | file corpus and the on-disk inverted index |
| `parity.py` | enumeration-parity analysis |
| `api.py` | orchestration, ranking features, ids, suppression |
| `diffio.py`, `walk.py`, `report.py`, `cli.py` | input, file discovery, output |

## 2. The normalized tree

tree-sitter produces a concrete syntax tree. `FlatTree` is a pre-order,
parallel-array copy of it with three normalizations:

* comments ("extras") and pure punctuation `( ) [ ] { } , ; .` are dropped, so
  layout and comment changes are not edits and argument lists are plain child
  sequences;
* operators and keywords are kept as leaves, because `<` versus `<=` is exactly
  the kind of change the tool exists to find;
* string literals without interpolation are single leaves.

Every node carries two hashes: `th` over kind, field and leaf text ("is this
subtree identical"), and `sh` with identifier and literal text abstracted
("does this subtree have the same shape"). Hashes are process-local and are
never written to disk.

Arrays instead of node objects were chosen for speed: building the tree is a
single cursor walk, and matching is integer comparisons on list columns.

## 3. Tree differencing

`treediff.match_trees` follows GumTree (Falleri et al., 2014) with changes:

1. *Top-down*: identical subtrees (equal `th`) are matched greedily from the
   tallest down, minimum height 2. When a subtree occurs several times, pairs
   are chosen by the similarity of their parents, then by equal child
   position, then by document distance. (Ranking by position within the two
   candidate lists is wrong when one side has more copies; a property test
   found this.)
2. *Bottom-up*: containers are matched when the Dice coefficient of their
   already-matched descendants is at least 0.5.
3. *Recovery* inside each matched pair: longest common subsequence on `th`,
   then on shape, then a weighted alignment of same-kind children.

*Twins.* Step 1 pairs identical subtrees one to one, and the rule for
choosing among several copies can pick the wrong one. In

```python
def a_0(a, b):
    return (a(a(), b()) + a())
```

change the first `a()` to `zz()`. Two copies of `a()` compete for the one
that is left. The edited copy wins, because its parent is the short argument
list `(a(), b())`, in which the untouched `b()` weighs more (Dice 0.32) than
it does in the whole sum that is the parent of the copy that really stayed
(0.23). The script then replaces the call `a()` by `zz()` instead of the name
`a` by `zz`, and replaces the second `a()` by an identical `a()`. The second
edit changes nothing, `is_noop` recognizes it and it is dropped; the first is
correct but one level above the token. It can be more than one level: in
`return ((a() + a[x]) + a[x])` with the first `a[x]` changed to `zz[x]`, the
cross-position match of `a[x]` leads step 2 to match the inner sum to the
outer one, and the script replaces the whole expression. The pattern made
from such an edit is correct but larger than it needs to be, so it is more
specific and can miss siblings that the token-level pattern would find.

A property test that demanded "one changed token gives one edit, of that
token" found both shapes, on about one run in a hundred with new examples.
What the diff does guarantee for a single-token change, and what the property
now states, is exactly one edit that is not a no-op, replacing one node that
contains the changed token; the two cases are tests of their own. Preferring,
among identical copies, the one whose ancestors and position correspond would
give the token-level edit in both. It changes which nodes are matched in
every diff with repeated subtrees, so it has to be judged on the benchmark,
and is on the roadmap.

The edit script is not the usual insert/delete/update/move list. Every edit is
one **child-range replacement** under a matched parent pair:
`Edit(parent_before, parent_after, before_children[lo:hi], after_children[lo:hi])`.
A leaf update, an insertion, a deletion, a wrap and a move are all instances
of it. This is the smallest unit that can be generalized, searched for and
transplanted with one mechanism. Reordered children become a single edit
spanning the affected range, so `f(a, b) -> f(b, a)` is one edit, not two.

### Coalescing: the parts of one change

The script is as fine-grained as the mapping allows, which is finer than the
change a person made. Rewriting `round(x, 2)` to `money(x)` gives two edits:
"replace the callee" under the call and "delete the second argument" under
its argument list. Generalized separately, each half matches code the other
half would not (`round(done / planned, 3)`), and transplants half of the
change (`money(done / planned, 3)`). The demo under `examples/` showed this
before it was fixed.

`treediff.coalesce` therefore groups edits that are parts of one change to one
expression and gives the group the single edit that covers it. Two edits are
parts of one change when

* their parents are at most two tree steps apart,
* no statement sequence (block, body, module, case) lies between them, and
* the children of their common ancestor that they touch are adjacent.

The third condition is what keeps independent edits apart: an unchanged child
between two edits (the operator of `a + b`, the `=` of an assignment, an
untouched argument, an untouched dictionary entry) separates them, so two
renames in one statement stay two patterns that are searched independently.

The whole and its parts are all searched, because a site can need half of a
change (an API rename with and without the dropped argument). A part is never
reported where the whole matches, and carries the feature `partial`, which
the ranking weighs.

Measured on the frozen corpus (`bench/RESULTS.md`, row "no edit
coalescing"): at the reporting threshold the candidates per diff on benchmark
A fall from 2.95 to 2.91 and their precision rises from 51.3% to 51.7%, with
0.3 points more recall. The effect is small on this corpus because its gold
sites received the complete edit, where whole and parts point at the same
place; the difference is in what the transplanted patch contains.

## 4. Generalization (anti-unification from one example)

Classic anti-unification needs two examples. A diff hunk is one example, so
the before/after pair itself decides what is essential:

* Nodes of the before side that do **not** survive into the after side are the
  *defect signature* (`SIG`). They stay concrete: same kind, same shape, same
  token text. A candidate must contain them exactly.
* Subtrees that survive unchanged are *kept* (`KEEP`). Identifiers and
  literals inside them become typed holes `$1, $2, ...`; a hole is keyed by
  `(kind, text)`, so the same name is the same hole everywhere (non-linear
  pattern).
* Context is kept too: up to two siblings on each side of the edit and a ring
  of `k` enclosing ancestors (default 3) with their other children. The ring
  stops at a function/class boundary. Large context subtrees are reduced to
  their kind.

The right-hand side is a template: literal text, references to kept subtrees
of the seed, and hole references. Insertions carry an anchor rule (start, end,
after or before a neighbour) derived from which holes the inserted code shares
with its neighbours.

An element that the seed put at the start or the end of its container (a new
last entry of a mapping, a new enum member) is reported at most once per
container, at the most similar position. Without this rule a mapping with four
entries produced four candidates, one after each entry. An insertion in the
middle of a container is not limited this way: an attribute added in front of
several functions of one `impl` block is several sites.

`pattern.anti_unify` is the ordinary two-example least general generalization
(Plotkin). It is used for tests and explanations, and is the building block
for merging several seeds, which the tool does not do yet.

### What stays concrete and why

Making untouched names holes is what lets `del cache[key]` match a seed
`del d[k]`. Making rewritten nodes concrete is what keeps precision: a pattern
derived from `<` -> `<=` only matches `<`. The cost is recall on siblings that
express the same defect with different syntax (see README, Limitations).

## 5. Matching

Matching a pattern against a file is constrained anti-unification between the
seed and the candidate:

* signature nodes must match exactly;
* kept nodes match softly. A hole may bind any expression in the same
  syntactic field ("widening", half credit); kept internal nodes must have the
  same kind and their children are aligned in order. Holes never bind
  operators or keywords;
* a binding conflict inside the edited region rejects the match; a conflict in
  the context only lowers the similarity;
* a site that already contains the after-side of the edit is rejected.

The matcher returns features, not a verdict: similarity of the edited region,
similarity of the context ring, how many holes bind the same text as in the
seed, and whether the match is exact in shape. Ranking is separate (section 8).

## 6. Transplant

The template is instantiated with the candidate's bindings, re-indented from
the seed's indentation to the site's, spliced into the file and re-parsed. A
candidate is kept only if the splice changes more than layout and the result
has no more syntax errors than the file had. The emitted patch is a unified
diff of exactly that splice. Parsing is the only validity check: the patch is
not type-checked or executed.

*Layout* is decided on the syntax trees, not on bytes. Text that differs in
more than white space has different tokens and is a change. Text that is equal
once white space is removed is compared node by node: the splice is layout
only if every syntax node it overlaps has the same type, the same number of
children and, for a token, the same text before and after. That keeps a
re-wrapped argument list out of the report and lets through a changed string
literal and a re-indented Python statement. An earlier version compared the
bytes with white space *and* brackets, commas and dots removed, because the
normalized tree drops those. It was wrong: brackets and dots decide the kind
of the node around them, so `(x for x in xs)` to `[x for x in xs]` and
`ast.Str` to `astStr` were rejected as layout. On the frozen corpus that bug
hid 3.3 points of recall@10 on benchmark A (71.2 to 74.5 at the time).

*Indentation.* The replacement is written at the site's base indentation:
a line of the template that starts with the indentation of the seed's line
starts with the indentation of the site's line instead, and what it is
indented beyond that is kept. Two cases needed more, and both were found by
tests written to fail first:

* A file indented with tabs and a file indented with spaces count a level
  of nesting differently, and a nested line of the replacement used to keep
  the seed's tab after the site's spaces. When the two files differ in this
  way, the extra indentation is counted in steps of the seed's file and
  written in steps of the site's. The step of a file is a tab, or the most
  common increase in leading spaces from one line to the next. Code of the
  site that the edit moves a level in or out (a wrapped statement) moves by
  whole levels in the same way.
* A line of the replacement that starts with the site's own code (a hole or
  a kept subtree, not literal text of the edit) was not re-based when the
  seed stood at column 0, and ended up to the left of the lines around it.

Two files that both use spaces keep the seed's widths, also where one
indents by two and the other by four. The step of a file is a guess, and a
wrong guess would spoil a transplant that is at worst wider than its
surroundings; this is the conservative choice and a known limit.

Neither fix changes a patch in the frozen corpus: every id, confidence and
patch of the 749 seeded runs is the same byte for byte before and after (a
one-off comparison, not a command in the repository). A seed and its sites
there come from one project, which has one indentation style.

A template variable that the site does not bind takes the seed's text. This
happens when the edit introduces a name that also occurs next to the seed: in
`p = dict(nx.shortest_path(g))` beside a line that already calls `dict`, the
inserted `dict` is a hole, so that the edit follows a rename where the site
has one. A site without that neighbour has nothing to rename it to. The
candidate says so in its evidence and in the feature `seed_names`. A kept
*subtree* without a counterpart at the site is not defaulted: the transplant
fails, because the seed's own expression is rarely right elsewhere.

The re-parse is incremental: tree-sitter reuses the tree of the file and
parses again only what the splice invalidates. A property test compares it
with a parse from scratch, and found that the two can count the errors of
code that does not parse differently, because error recovery depends on which
parts of the old tree are reused (`function + 1a, b) {` in JavaScript: four
errors against five). In 160,000 random splices into the test's four sample
files the counts differed 75 times, all in JavaScript, and never on whether
there was an error at all (a one-off measurement, not a command in the
repository). For a file that parsed cleanly before, that is the whole
decision, so the filter decides as a fresh parse would. For a file that
already had syntax errors the filter compares two counts, and an off-by-one
in the incremental one can keep or drop a transplant that a fresh parse would
judge the other way. That is accepted, and on the roadmap.

Validation is the expensive step of a check, so it is done as late and as
cheaply as possible:

* The re-parse is incremental. `FlatTree` keeps the tree-sitter tree it was
  built from; a transplant copies it, applies the edit and lets tree-sitter
  re-parse only what the splice invalidated. Syntax errors are counted on the
  tree-sitter tree directly, visiting only subtrees flagged as containing an
  error, so no normalized tree is built for a patched file. A property test
  checks that the incremental count equals the count of a parse from scratch.
* Matches are transplanted best first, and only as many as can be reported:
  confidence does not depend on the transplant (it is a filter, section 8),
  so it is known before the transplant and the loop stops once
  `max_candidates` candidates are at least as confident as the next match.

Measured on a sample of 12 cases of each benchmark (six systems, one process)
before and after this change: 406.9 s to 18.9 s for the whole sample; median
check latency 86 ms to 37 ms on benchmark A and 1992 ms to 140 ms on
benchmark B, whose seeds are whole commits; 95th percentile 1781 ms to 158 ms
and 5781 ms to 176 ms. The slowest single check, a 14-edit seed with 2069
raw matches in three large files, went from 28.1 s to 0.17 s. Rankings were
unchanged.

## 7. Search and the index

`search.Corpus` lists files (via `walk.py`: `.gitignore` semantics without
calling git, generated/vendored/minified/binary/oversized files skipped).

The index (`.siblint/index.sqlite`) stores per *blob* a set of 63-bit feature
hashes: node kinds, parent/child and grandparent/parent/child kind chains
(normalized AST-shape n-grams), identifier and literal tokens, and enumeration
keys. A pattern *requires* the features of its signature and of the edited
parent kind. A file without them cannot match and is not parsed.

* Pruning is sound by construction: it uses only features exact matching also
  requires. It cannot lose a true match; it can only fail to prune.
* Blobs are keyed by content hash and language, files by path with size and
  mtime. A refresh parses only files whose stat changed *and* whose content
  hash is new, so branch switches and renames are cheap.
* Corpora under 64 files are scanned directly and no index is written.
* The directory writes its own `.gitignore` (`*`), so it never shows up in
  `git status`.
* The index is a cache and is treated as one. A restored copy in a fresh
  clone (new timestamps, same bytes) is re-hashed and nothing is parsed. An
  index file that is not a database is replaced. A directory that cannot be
  written, or an index another process holds locked, is left alone and the
  check scans every file; the report is the same.
* The report with the index equals the report of a full scan. That is tested
  on benchmark cases with the index forced on (`tests/test_search.py`) and
  checked on every diff `siblint bench perf` measures.

### Cutting off patterns that match too much

An edit to a common construct generalises to a pattern that matches thousands
of sites. All of them rank as idioms and none is reported, but finding them
all dominated a check on a large checkout: the index cannot help, because
such a pattern requires nothing rare.

The confidence model makes it possible to stop early without changing the
report. Confidence falls with the number of matches of the pattern
(`log_matches` has a negative coefficient) and every other feature is
bounded: the features of one match lie in [0, 1], and no more holes are bound
to the seed's text than are bound at all. `api.match_limit` computes, from the
coefficients, the size of the pattern's signature and whether it is a part of
a coalesced edit, the number of matches beyond which even a perfect match is
below `--min-confidence`. With the shipped model at the default threshold that
is about 4,000 matches for a pattern with one signature node and about 18,000
for six or more; a part of a coalesced edit is cut at an eighth of that. A
pattern over its limit is no longer matched, and a file that only such
patterns could match is not read.

* **The report is the same.** The count only grows, so a pattern over its
  limit stays over it whatever the rest of the repository holds. This is
  tested three ways: a property test that no feature vector past the limit
  scores at or above the threshold, for arbitrary coefficients; a comparison
  of the reports with and without the cut-off on benchmark cases at three
  thresholds; and `siblint bench perf`, which runs every diff both ways and
  fails if id, confidence or patch of any candidate differ.
* **The whole of a coalesced edit** keeps being matched while one of its
  parts is still in the running, because its sites hide the parts.
* **No threshold, no cut-off.** The Python API's default
  (`min_confidence=0`), `explain`, `apply`, the benchmark runner and the
  calibration see every match.
* `stats.raw_matches` counts the matches found before a pattern was cut, and
  `stats.patterns_cut` the patterns that were. `Config(cutoff=False)` switches
  the cut-off off, for measuring it.

Measured by `siblint bench perf` on 30 December 2026 (`bench/PERF.md`), a
warm check with the default limits, without and with the cut-off: the last
ten commits of vuejs/core as one diff 35.7 s and 8.3 s (21 patterns cut, the
same 7 candidates); the last ten commits of cargo 44.7 s and 16.9 s (28 cut,
the same 50 candidates); the last commit of cargo 6.9 s and 2.2 s, where
1,261 files were parsed before and 353 are now. On Flask (83 files) no
pattern reaches its limit and nothing changes. What remains is mostly
parsing and the patterns that stay under their limit.

## 8. Ranking and confidence

`confidence = sigmoid(w . features)` over: edited-region similarity, context
ring similarity, the fraction of holes bound to the seed's text and the
fraction bound at all, path proximity (same file 1.0, same directory 0.7,
shared prefix otherwise), exactness of shape, signature size, whether the
pattern is one part of a coalesced edit, and log10 of the number of sites the
pattern matches (a pattern that matches hundreds of sites is weak evidence at
each of them).

Transplant success is deliberately not one of the features. It acts as a
filter: a candidate whose transplant fails is dropped, or, when the filter is
switched off, kept without a patch at half its confidence. Keeping it out of
the model is what allows confidence to be computed before the expensive step
(section 6).

### Fitting

The coefficients live in `src/siblint/calibration.json` and are fitted by
`siblint bench calibrate`: L2-regularised logistic regression (Newton's
method, written out, no dependency) on every candidate siblint has for the 672
seeded runs of benchmark A, 44,018 pattern candidates of which 1,533 are sites
the author of the commit changed in the same commit. `bench/CALIBRATION.md` is
the generated report; the figures below are from it.

* **The hand-set weights that came first were not a probability.** They
  ordered candidates reasonably, but their mean distance between confidence
  and observed hit rate was 12.3 points and their Brier score (0.0451) was
  worse than always predicting the base rate (0.0336). Fitted, and
  cross-validated by project so that no candidate is scored by a model that
  saw its project, the distance is 0.5 points and the Brier score 0.0203.
  In-sample it is 0.0193, so ten coefficients on 44,018 examples overfit
  little.
* **What the data says about the features.** The share of holes bound to the
  seed's own text is by far the strongest signal: a site whose names all
  differ from the seed's is rarely changed in the same commit. Holes bound to
  *different* text count against a site (the negative coefficient on the
  fraction bound). Exactness of shape and edited-region similarity carry
  almost nothing once the rest is known. The penalty per decade of matches is
  larger than the hand-set one.
* **The label is a lower bound.** A hit is "the author changed it in this
  commit". A real sibling the author missed is a miss, which is the very case
  the tool exists for. Confidence therefore understates "is a sibling", by an
  amount this corpus cannot measure.
* **Collecting depends on the model, slightly.** When two patterns match the
  same site, the more confident one reports it, so the candidates (and their
  features) shift a little when the coefficients change. Collect-and-fit is
  repeated until the installed model reproduces itself to four decimals,
  which has taken two or three rounds.
* **Parity is not fitted.** Parity candidates come from 16 of the 242 cases
  and three projects supply most of them. A model on that would be a model of
  those projects, so the hand-set parity score is only multiplied by one
  factor (0.30), the ratio of hits to the sum of scores. Cross-validated, the
  result is worse than predicting the base rate (Brier 0.2148 against 0.1920):
  the score separates nothing. It is reported as it is.
* **Fitted on small snapshots.** A benchmark snapshot has at most 24 files.
  In a whole repository the same pattern has more matches, so `log_matches`
  is outside the range the fit saw and confidence comes out lower.
  Calibration on whole repositories is not measured.

* **The fit did not improve the ranking.** The benchmark keeps the hand-set
  weights as an ablation (`Config(hand_set_weights=True)`, row "siblint,
  hand-set weights"). recall@k and MRR on benchmark A moved by less than a
  point (recall@10 74.5 to 74.1, MRR 0.686 to 0.685). On benchmark B, which
  the fit never saw, recall@1 lost one of 77 cases and recall@5 two (18.2% to
  16.9%, 37.7% to 35.1%); recall@10 stayed at 40.3%. The likely reason is in
  the labels: benchmark A holds the siblings authors found themselves, which
  resemble the seed down to the identifiers, and the model learns to prefer
  those; the missed ones of benchmark B resemble it less. What the fit bought
  is at the threshold, below.

### The default threshold

With a fitted probability the old default of 0.5 means "more likely than not
a site the author would have changed too". On held-out projects that reports
1.33 candidates per diff at 69.3% precision and finds 47.1% of the sites,
where the hand-set weights at 0.5 reported 4.48 at 38.2% and found 70.0%.
A check whose purpose is to find the sites a patch missed should not give up
a third of them for the sake of a round number, so the default is 0.2: 2.90
candidates per diff, 50.2% precision, 64.9% recall on benchmark A, and on
benchmark B 2.91 candidates per diff with 29.9% of the follow-up sites found
(the hand-set weights at 0.5: 12.75 and 35.1%). That is about five points of
recall less than before on each benchmark, for a third fewer candidates per
diff on A and less than a quarter as many on B. Parity candidates, at 0.28,
stay visible. 0.5 remains the line between `warning` and `note` in the SARIF
and GitHub formats, and is the value to pass when a report should fail a
build only if it is probably right.

### What is counted as a match

`log_matches` counts the matches of the pattern outside the lines the diff
itself changes. It used to count every match, which gave every candidate of a
diff a lower confidence when the tree was from before the change (the seed's
own site still matches) than when it was from after it. A test holds that
case equal.

### An unapplied patch and an applied one

The two ways of giving siblint a diff still analyse two different trees.
`check --patch` on a tree the patch has not been applied to sees the changed
files as they are on disk; `check` on the working tree sees them with the
change in. Next to the seed that matters. An insertion point two statements
below the seed's own matches before the patch is applied and counts as
already fixed afterwards. The seed's own function is part of a neighbour's
context ring, with the old code in one tree and the new code in the other.

Measured once, not by a command in the repository: for each of the 749
seeded runs of the corpus the case was unpacked and checked with the patch,
the patch was applied, and the case was checked again, without a threshold;
ids, confidences and code were compared. 628 runs gave the same report. Of
the other 121, 70 had candidates only before applying (352 candidates, 337
of them in a file the patch changes, 62 with confidence 0.2 or more), 40 had
candidates only after (173, 166 and 12), and in 30 only confidences
differed. The largest shift in the confidence of a candidate both reports
have was 0.004 in the median of those runs, above 0.06 in a tenth of them,
and 0.53 at most.

The benchmarks run in the first mode. Analysing an unapplied patch against
the files as they will be once it is applied would make the two modes equal
by construction. It is on the roadmap and not done, because locations and
patches then have to be mapped back to the tree on disk.

## 9. Enumeration parity

A second, independent analysis (`parity.py`). An enumeration site is a
`match`/`switch`, an `if`/`elif` chain testing one subject (equality,
membership, `isinstance`), a dict/object/map literal's keys, or an enum
definition. When the diff adds or removes a key at one site, other sites that
share at least two keys and at least 60% of the smaller key set are the same
family; those that lack the added key or still have the removed key are
reported. A default arm multiplies confidence by 0.6. Parity candidates have
no patch: the tool cannot know what the missing arm should do.

The two analyses can point at the same container: the pattern analysis sees a
place to insert the seed's new entry, the parity analysis sees an enumeration
that lacks a key. The parity candidate is the one reported. It names the
missing key, and it does not propose the seed's value for it, which for a
different mapping (colours instead of subjects) would be wrong.

## 10. Identity, suppression, baseline

A candidate id is `SIB-` plus 12 hex digits of SHA-256 over the analysis, the
pattern fingerprint, the file path, the whitespace-collapsed source lines of
the site and an ordinal among identical sites in that file. It does not
include line numbers, so unrelated edits above a site do not change its id.

Suppression: `siblint: ignore` on the site's line or in a comment on the line
above; `siblint: ignore[ID,...]` restricts it to given candidate or pattern
ids; `siblint: ignore-file` in the first 2 KB skips a file. A baseline file
(`.siblint-baseline.json`) lists ids to hide. The default baseline may be
absent; a baseline that is named on the command line and missing, or present
and not a baseline, is an error (exit status 2). A file that hides findings
must not be skipped in silence.

## 11. Decisions taken under uncertainty

* **Default threshold.** `siblint check` reports candidates with confidence
  >= 0.2 (section 8 has the reasoning); the Python API returns everything.
* **No cross-language matching.** A pattern only searches files parsed by the
  same grammar. TypeScript and TSX are different grammars and are not
  searched across.
* **Added and deleted files are not seeds.** Only modified files produce
  patterns.
* **Whole-file and oversized edits are skipped** (reported under `skipped`)
  rather than generalized badly.
* **Ids are assigned before filtering.** The ordinal inside a candidate id
  counts every match of the pattern in the file, reported or not, so the id of
  a site does not change with `--min-confidence`, `--max-candidates` or the
  transplant filter.
* **A very common shape is an idiom.** The more sites a pattern matches,
  the lower each one ranks; a shape with thousands of matches stays below the
  default threshold however similar the sites are. Fixing one of two thousand
  identical statements therefore reports nothing by default, which is wrong
  for a mechanical migration and right for `i += 1`.
* **A file with one very long line is minified**, including a hand-written
  one. It is not searched.
* **A directory inside a work tree is a repository of its own.** `--repo DIR`
  for such a directory checks that directory only, with paths and ids
  relative to it. Looking up the work tree's root instead would make a check
  from a subdirectory equal to one from the root, and would change what the
  argument means for anyone who uses it to check one package of a large
  repository. The behaviour is kept, documented and tested.
* **The command line refuses a threshold that cannot be met.**
  `--min-confidence` outside 0 to 1 is a usage error, because a threshold in
  percent would otherwise pass every diff without a word. The Python API
  takes any number, as before.
* **Indentation is translated only between tabs and spaces** (section 6).
* **Text without a diff is an error; an empty patch is not.** A patch file
  that holds something other than a diff (a saved error page, the output of
  a command that failed) used to parse as a diff without changes and pass.
  It is now refused, as `git apply` and `patch` refuse it. An empty patch
  still means "no changes", so that `git diff | siblint check --patch -`
  works on a clean tree.
* **The pairing of identical subtrees is left as it is** although it reports
  some edits above the changed token (section 3, "Twins"). The alternative
  rule changes the matching of every diff with repeated subtrees, and a
  change of that reach is only kept when the full benchmark, the fit and the
  tables have been redone with it. The property test states what the diff
  guarantees today, and the roadmap has the rule.
* **A full-overlap parity candidate stays at 0.27 to 0.28**, below some
  loosely matched pattern candidates. On the benchmark 100 of the 349 parity
  candidates with a hand-set score of 0.9 or more are sites the fix changed,
  which is that rate; raising the number would make it look like stronger
  evidence than the data shows. The README explains the order under
  "Confidence".
* **A plain `pytest` derives its examples; new examples are a run of their
  own.** A test suite that passes or fails by the draw cannot gate a commit.
  The randomized run is a separate command and CI job, its seed is printed,
  and what it finds is added to the property with `@example`.
* **The README shows the report folded at 88 columns**, which is where
  GitHub cuts a code block off. The text format itself does not wrap its
  lines; folding them to the terminal is on the roadmap.
* **The seed is described as it was.** A candidate's `seed` gives the path
  and lines of the edited code before the change, also when the diff renames
  the file.
* **`explain` and `apply` do not validate what they were not asked for.** A
  candidate id is known before its transplant, so a run that names ids
  (`Config.only`) re-parses only for those. Finding the matches still costs
  what `check` costs.
* **README numbers are generated.** Tables in the README sit between markers
  and are written by `siblint bench readme` from `bench/results.json` and
  `bench/perf.json`; the results figure is drawn from the same file by
  `siblint bench figure`; the pasted quickstart output is compared with a
  real run, folded at 88 columns; the tables of `docs/PAPER.md` are compared
  with the README's. All of these are tests, so the documents cannot drift
  from the code without a red build.
* **Commit signing.** Commits in this repository are unsigned. The signing key
  available in the environment they were made in is not registered with the
  hosting account, and an unverifiable signature is worse than none.
* **Two benchmark projects are skipped for licensing.** The miner verifies
  the license file at the root of every project before it freezes anything.
  Celery's license file also covers its documentation under CC BY-SA, and
  date-fns no longer keeps a license file at the repository root; both are
  skipped rather than argued about. The reasons are recorded in
  `bench/manifest.json`.

## 12. Benchmark corpus exclusion

The benchmark corpus deliberately excludes security-related material: commits
and repositories about vulnerabilities, CVEs, exploits, sanitization,
cryptography or malware are filtered out by the miner, and biology and
chemistry projects are not mined. The corpus covers ordinary correctness and
behaviour fixes only. Results therefore say nothing about how well siblint
finds sibling sites of security fixes.

## 13. Benchmark design

`bench/mine.py` mines the cases and never imports siblint or tree-sitter: it
works on `git` output and a regex lexer, so the benchmark cannot inherit the
blind spots of the tool it measures. Two change blocks are "the same edit"
when their token deltas are equal after every name and literal that also
occurs in the surrounding kept code is replaced by a placeholder.

* **Benchmark A, multi-site fixes.** One commit that makes the same edit at 2
  to 12 sites. Every site is the seed once; the other sites are the gold set.
* **Benchmark B, follow-up fixes.** A commit and a later commit (within 365
  days) that makes the same edit to code that already existed, untouched, at
  the time of the first. The first commit is the seed, the later site is gold.

A frozen case holds the files the commit touched at the parent commit plus
other files of the same directories up to a size cap, addressed by SHA-256
under `bench/fixtures/blobs`. That keeps the benchmark offline and small, and
has a cost that has to be stated: a system searches a few files, not the
repository, so precision is measured against fewer distractors than a real
run has.

A prediction is a line range. It is a hit when it overlaps a gold site in the
same file; an insertion is hit by pointing at either line next to the
insertion point. Predictions that re-hit an already found site are removed
before scoring. Recall and MRR are averaged per case and then over cases;
precision is pooled over all predictions shown. Whatever is not gold counts
against precision, including true siblings that the commit did not touch, so
precision is a lower bound.

The baselines get the same inputs. `grep` ranks lines by the summed inverse
document frequency of the identifiers they share with the changed lines.
`clone` abstracts identifiers and literals of the changed lines and ranks
equally tall windows by the Dice similarity of token bigrams: token-clone
search without anti-unification. The ablations switch off the context ring,
consistent (non-linear) bindings, the transplant filter, and edit coalescing.

`bench/AUDIT.md` records a hand audit of a seeded sample of the frozen cases
and the miner's own false-positive patterns.
