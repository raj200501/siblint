# siblint: finding the sibling sites a patch missed, from the patch alone

Technical report for siblint 0.1.0. Every figure in it is copied from a file
committed to the repository. The tables are the generated blocks of the
[README](../README.md); the other numbers are from
[`bench/RESULTS.md`](../bench/RESULTS.md),
[`bench/CALIBRATION.md`](../bench/CALIBRATION.md),
[`bench/PERF.md`](../bench/PERF.md), [`bench/AUDIT.md`](../bench/AUDIT.md),
[`bench/manifest.json`](../bench/manifest.json) and [`DESIGN.md`](DESIGN.md).

## Abstract

A fix is often needed in more than one place, and a patch that repairs only
the site named in the bug report passes review, because nothing in the diff
shows what is missing. siblint is a deterministic pre-merge check for that
case. It parses both sides of a diff, generalizes each edit from its single
example into a structural pattern (the code the edit rewrote stays concrete,
the names and literals it left alone become typed holes), finds other code
that matches, and transplants the edit to each match as a patch that must
still parse. A second analysis reports enumerations that lack a member the
diff added elsewhere. On a frozen corpus mined from 22 open-source projects,
siblint's top candidate hits a site the author also changed 70.9% of the time
on 242 multi-site cases, and 74.1% of the other sites are among its first
ten candidates. An identifier-grep baseline finds more of them within ten
(79.5%) and ranks them worse (48.1% for the top candidate). On 77 follow-up
fixes, where the author of the first commit missed the site, siblint has it
among the first ten for 40.3% of the cases, against 24.7% and 27.3% for the
two baselines; a hand audit judged about a third of the sampled cases to be
coincidences. Confidence is a logistic model with ten fitted coefficients. It
is calibrated for pattern candidates and not for enumeration-parity
candidates. The corpus excludes security-related changes by design.

## 1 Problem

Two kinds of site are missed. A defective expression was copied into a second
function, and the patch fixes one copy. Or a construct was extended (a new
enum member, a new key) and another `switch` or mapping over the same members
was not. In both cases the patch is correct as far as it goes, the tests
pass, and review sees only the lines that changed. The same is reported for
patches written by coding agents; Cognition's
[FrontierCode 2.0 write-up](https://cognition.com/blog/frontier-code-2.0) is
one account of it.

A case from `vuejs/core`: commit `862edfd91a2c` extended a guard in
`processPropsDestructure` and left the same guard in
`transformDestructuredProps`, further down in the same file, as it was. A
second commit, `287bd999942e`, fixed it two days later. Given the first commit
alone, siblint reports that one site with confidence 0.23, just above its
default reporting threshold of 0.2, and proposes the change the second commit
made.

The task: given a repository and a diff, list the sites the diff did not
touch that probably need the same edit, best first, each with the evidence it
was found on and a patch where one can be built. The constraints are those of
a pre-merge check. It has to work on any checkout, including one that does
not build, so it uses syntax only: no types, no data flow. It has to give the
same report for the same input, so nothing is sampled and nothing is learned
at run time. And it has one example of the edit, the diff itself.

## 2 Method

The pipeline is: parse, edit script, one pattern per edit, search, transplant,
rank. Enumeration parity runs beside it on the same parse.
[`DESIGN.md`](DESIGN.md) has the reasoning behind each step.

### 2.1 Parsing and language adapters

Files are parsed with tree-sitter [12], which builds a concrete syntax tree
and gives a usable one for code with syntax errors. siblint copies the tree
into pre-order parallel arrays and normalizes it. Comments and pure
punctuation are dropped, so layout changes are not edits. Operators and
keywords stay as leaves, because `<` against `<=` is the kind of change the
tool exists to find. A string literal without interpolation is one leaf.
Every node has two hashes: one over kind, field and leaf text (is this
subtree identical), one with identifier and literal text abstracted (does it
have the same shape).

A language is one `LanguageSpec`: the file extensions, the grammar, the node
kinds that are identifiers, literals, atomic strings and scope boundaries,
and optionally an extractor for the parity analysis. The Go adapter is 36
lines. Python, JavaScript, TypeScript with TSX, Go and Rust are supported. A
pattern searches only files of its own grammar.

### 2.2 Edit script and coalescing

Before and after of each changed file are matched node to node in the phases
of GumTree [1]: identical subtrees top-down from the tallest (minimum height
2), containers bottom-up when the Dice coefficient of their matched
descendants is at least 0.5, then recovery inside each matched pair. The
script is not the usual list of insert, delete, update and move actions.
Every edit is one replaced range of children under a matched pair of parents.
That covers all four actions and a wrap with one mechanism, and it is the
smallest unit that can be generalized, searched for and transplanted.

The script is finer than the change a person made. Rewriting `round(x, 2)` to
`money(x)` yields two edits, a new callee and a dropped argument. Generalized
separately, each matches code the other would not and transplants half of the
change. Edits are therefore coalesced when their parents are at most two tree
steps apart, no statement sequence lies between them, and the children of
their common ancestor that they touch are adjacent. The whole and its parts
are all searched; a part is never reported where the whole matches.

### 2.3 Generalization: one pattern from one example

Anti-unification is the operation that computes generalizations [2]; in its
classic form it generalizes two examples. A diff hunk is one, so the
before/after pair decides what is essential. Nodes of the before side that do
not survive into the after side are the *defect signature* and stay concrete:
same kind, same shape, same token text. Subtrees that survive are kept, and
the identifiers and literals inside them become typed holes. A hole is keyed
by kind and text, so one name is one hole everywhere and a match has to bind
it consistently. Context is part of the pattern: up to two siblings on each
side of the edit, and a ring of 3 enclosing ancestors with their other
children that stops at a function or class boundary. The after side becomes a
template of literal text, kept subtrees and hole references.

Untouched names as holes let a seed `del d[k]` match `del cache[key]`.
Rewritten nodes kept concrete hold the precision: a pattern from `<` to `<=`
matches only `<`. The price is every sibling that spells the defect
differently.

### 2.4 Index and exact matching

An inverted index under `.siblint/` stores, per file content, a set of 63-bit
feature hashes: node kinds, parent/child and grandparent/parent/child kind
chains, identifier and literal tokens, and enumeration keys. A pattern
requires the features of its signature and of the edited parent kind, and a
file without them is not parsed. The pruning uses only features that matching
also requires, so it cannot lose a match. Repositories with fewer than 64
source files are scanned without an index.

Matching is exact on the signature and soft on the rest. A hole may bind any
expression in the same syntactic field, at half credit, and never an operator
or a keyword. A binding conflict inside the edited region rejects the match;
in the context it only lowers the similarity. A site that already contains
the after side is rejected. The matcher returns features, not a verdict.

An edit to a common construct gives a pattern that matches thousands of
sites, and the index cannot prune for it. Confidence falls with the number of
matches and every other feature is bounded, so there is a count beyond which
no match can reach the reporting threshold: about 4,000 for a pattern with
one signature node, about 18,000 for six or more. A pattern past its limit is
not matched further. The report is the same with and without this cut-off;
the performance measurement fails otherwise.

### 2.5 Transplant and the re-parse filter

For each match, best first, the template is instantiated with the bindings of
the site, re-indented, spliced into the file and re-parsed incrementally. The
candidate is kept only if the splice changes more than layout and the file
has no more syntax errors than it had. The patch shown is the unified diff of
that splice. Parsing is the only validation: a patch is not type-checked or
run, it can name something that is not in scope at the site, and it never
adds an import.

### 2.6 Enumeration parity

A second analysis needs no pattern. An enumeration site is a `match` or
`switch`, an `if`/`elif` chain that tests one subject, the keys of a mapping
or object literal, or an enum definition. When the diff adds or removes a
member at one site, other sites that share at least two members and at least
60% of the smaller member set are the same family, and those that lack the
added member or still have the removed one are reported. A default arm
multiplies the confidence by 0.6. Parity candidates have no patch: siblint
cannot know what the missing arm should do.

### 2.7 Ranking and the fitted confidence model

Confidence is a logistic function of the features of a match: similarity of
the edited region, similarity of the context ring, the fraction of holes
bound to the same text as in the seed, the fraction bound at all, path
proximity (same file 1.0, same directory 0.7), exactness of shape, signature
size, whether the pattern is one part of a coalesced edit, and log10 of the
number of sites the pattern matches. Transplant success is a filter and not a
feature, so confidence is known before the expensive step.

The ten coefficients are fitted by L2-regularised logistic regression on
every candidate siblint has for the 672 seeded runs of benchmark A: 44,018
pattern candidates, of which 1,533 are sites the author changed in the same
commit. That label is a lower bound. A real sibling the author missed counts
as a miss, and that is the case the tool exists for. The strongest signal is
the share of holes bound to the seed's own text (coefficient +4.35); the
number of matches counts against a site (-1.49 per decade). `siblint check`
reports from confidence 0.2. Parity candidates come from 16 of the 242 cases,
too few to fit a model on; their hand-set score is multiplied by one fitted
factor, 0.30.

### 2.8 Noise control

Git-ignored, generated, vendored, minified and binary files and files larger
than 1 MB are not searched. Sites the diff already covers are dropped. A
shape that repeats many times is an idiom and ranks low through the
match-count feature. Accepted candidates are hidden by a `siblint: ignore`
comment or a baseline file, which works because a candidate id does not
depend on line numbers, thresholds or the order of the report. The same
repository and diff give the same report, and there is no network access.
Output is text, JSON ([`SCHEMA.md`](SCHEMA.md)), SARIF 2.1.0 [13] or GitHub
annotations.

## 3 Evaluation

### 3.1 Corpus

Both benchmarks are mined by [`bench/mine.py`](../bench/mine.py) from the
history of 22 permissively licensed projects and frozen under
`bench/fixtures`, so that they run offline. The miner does not import siblint
or tree-sitter. It works on `git` output with a regex lexer, takes commits
whose message looks like a fix, and calls two change blocks the same edit
when their token deltas are equal after every name and literal that also
occurs in the surrounding kept code is replaced by a placeholder. A frozen
case holds the files the commit touched, as they were at the parent commit,
and neighbours from the same directories: at most 24 files.

A prediction is a line range, and a hit when it overlaps a site the human
changed. Everything else counts against precision, including real siblings
the commit did not touch, so precision is a lower bound. Recall and MRR are
averaged per case and then over cases; precision is pooled.

A hand audit read 44 of the cases in full
([`bench/AUDIT.md`](../bench/AUDIT.md)). All 30 sampled benchmark A cases are
real sibling sets, but only 14 of them (47%) are behaviour fixes. The other
16 are refactors, renames, typing changes, expectation updates and features
applied at several sites, so the corpus is multi-site edits in fix-labelled
commits, not multi-site bug fixes. Of the 14 sampled benchmark B cases, 9
(64%) are missed siblings and 5 (36%) are coincidences: the later commit
makes a token-identical edit for its own reasons. Benchmark B rates therefore
have a ceiling of roughly two thirds, and with 14 cases the 95% interval for
that share is roughly 39% to 84%. The audit also found fragmentation. One
removal of a match arm across eight sites was mined as a six-site and a
two-site case, and a system that finds the sites of the other fragment is
charged with false positives.

The tables were produced on:

<!-- from-readme:environment -->
- Date: 2026-12-30
- siblint 0.1.0, Python 3.11.18, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39
- CPU: Intel(R) Xeon(R) Processor @ 2.10GHz (4 cores), 15.7 GiB RAM, 1 worker process(es)
- Fixtures: digest `b9569dac45825f19`
<!-- /from-readme:environment -->

### 3.2 Benchmark A: multi-site fixes

One commit made the same edit at 2 to 12 sites. The repository is put at the
parent commit, siblint gets the hunk of one site as the seed and is scored on
the other sites; every site is the seed once. That gives 242 cases and 672
seeded runs, with 2.58 sites to recover per run on average.

<!-- from-readme:benchmark-a -->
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
<!-- /from-readme:benchmark-a -->

siblint ranks better than both baselines. Its top candidate is a hit 70.9% of
the time, against 48.1% and 47.3%, and its MRR is 0.685 against 0.574 and
0.533. It does not find more: its recall@5 (71.5%) is level with grep's
(70.4%), and at ten candidates grep is ahead, 79.5% to 74.1%.

At the default threshold siblint reports 2.91 candidates per diff, 51.7% of
them hits, and finds 65.0% of the sites:

<!-- from-readme:benchmark-a-threshold -->
| system (confidence >= 0.2) | candidates per diff | precision | recall |
| --- | ---: | ---: | ---: |
| siblint | 2.91 | 51.7 | 65.0 |
| siblint, no context ring | 2.86 | 45.6 | 57.4 |
| siblint, no consistent bindings | 2.96 | 52.5 | 65.5 |
| siblint, no transplant filter | 2.91 | 51.8 | 65.4 |
| siblint, no edit coalescing | 2.95 | 51.3 | 64.7 |
| siblint, hand-set weights | 11.68 | 16.8 | 77.1 |
<!-- /from-readme:benchmark-a-threshold -->

The confidence model was fitted on this benchmark, so the figures above are
in-sample for its coefficients. Cross-validated by project, a threshold of
0.2 gives 2.90 candidates per diff, 50.2% precision and 64.9% recall (section
3.6).

By language and by kind of edit:

<!-- from-readme:benchmark-a-languages -->
| language | cases | siblint recall@10 | siblint MRR | identifier grep recall@10 | identifier grep MRR | token-clone search recall@10 | token-clone search MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| go | 59 | 71.6 | 0.642 | 78.0 | 0.525 | 75.1 | 0.510 |
| javascript | 35 | 80.0 | 0.645 | 82.9 | 0.546 | 61.0 | 0.406 |
| python | 61 | 81.6 | 0.813 | 83.8 | 0.626 | 75.9 | 0.608 |
| rust | 59 | 65.9 | 0.653 | 74.2 | 0.586 | 69.8 | 0.563 |
| typescript | 28 | 73.2 | 0.615 | 80.1 | 0.570 | 73.8 | 0.509 |
<!-- /from-readme:benchmark-a-languages -->

<!-- from-readme:benchmark-a-categories -->
| edit category | cases | siblint recall@10 | siblint MRR | identifier grep recall@10 | identifier grep MRR | token-clone search recall@10 | token-clone search MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| delete | 21 | 81.4 | 0.739 | 88.3 | 0.717 | 90.2 | 0.676 |
| insert | 94 | 58.5 | 0.494 | 65.7 | 0.404 | 63.7 | 0.432 |
| replace | 72 | 87.6 | 0.859 | 89.4 | 0.708 | 80.9 | 0.672 |
| update-identifier | 26 | 74.4 | 0.713 | 84.6 | 0.714 | 57.7 | 0.361 |
| update-literal | 14 | 95.2 | 0.964 | 92.3 | 0.677 | 88.1 | 0.626 |
| update-operator | 15 | 77.1 | 0.663 | 84.4 | 0.448 | 63.3 | 0.503 |
<!-- /from-readme:benchmark-a-categories -->

Grep has the higher recall@10 in every language and in every edit category
except literal updates. Token-clone search is also ahead of siblint for Go,
Rust, TypeScript, deletions and insertions. siblint has the higher MRR in
every row but one: for identifier updates it has 0.713 and grep 0.714. Pure
insertions, the largest category with 94 cases, are where siblint and grep do
worst; siblint finds 58.5% of those sites within ten candidates. By language,
Rust has siblint's lowest recall@10 (65.9%).

### 3.3 Benchmark B: follow-up fixes

A commit, and a later commit within 365 days that makes the same edit to code
that already existed, untouched, at the time of the first. The first commit
is the seed and the later site is the one gold site. There are 77 cases from
17 projects.

<!-- from-readme:benchmark-b -->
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
<!-- /from-readme:benchmark-b -->

Most follow-up sites are not found. The site is first for 16.9% of the cases
and among the first ten for 40.3%. Both baselines find fewer at every k
(24.7% and 27.3% at ten). At the default threshold siblint finds 29.9% of the
sites:

<!-- from-readme:benchmark-b-threshold -->
| system (confidence >= 0.2) | candidates per diff | precision | recall |
| --- | ---: | ---: | ---: |
| siblint | 2.91 | 10.3 | 29.9 |
| siblint, no context ring | 3.18 | 8.2 | 26.0 |
| siblint, no consistent bindings | 2.92 | 10.2 | 29.9 |
| siblint, no transplant filter | 2.92 | 10.2 | 29.9 |
| siblint, no edit coalescing | 2.94 | 10.2 | 29.9 |
| siblint, hand-set weights | 27.81 | 1.7 | 46.8 |
<!-- /from-readme:benchmark-b-threshold -->

Precision is low by construction. One site per case is gold, and every other
candidate counts as wrong whether or not it is a sibling. With the ceiling
the audit found, a perfect tool would not score 100% either.

<!-- from-readme:benchmark-b-languages -->
| language | cases | siblint recall@10 | siblint MRR | identifier grep recall@10 | identifier grep MRR | token-clone search recall@10 | token-clone search MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| go | 18 | 38.9 | 0.247 | 22.2 | 0.107 | 11.1 | 0.087 |
| javascript | 11 | 81.8 | 0.465 | 45.5 | 0.162 | 45.5 | 0.149 |
| python | 11 | 18.2 | 0.104 | 9.1 | 0.120 | 9.1 | 0.098 |
| rust | 23 | 26.1 | 0.212 | 8.7 | 0.067 | 26.1 | 0.169 |
| typescript | 14 | 50.0 | 0.279 | 50.0 | 0.309 | 50.0 | 0.197 |
<!-- /from-readme:benchmark-b-languages -->

There are too few cases per language to rank the languages. The table still
shows where siblint has no lead: for TypeScript all three systems find half
of the sites and grep has the higher MRR, for Rust token-clone search equals
siblint's recall@10, and for Python siblint finds 18.2% of the sites with a
lower MRR than grep.

### 3.4 Baselines

Both baselines get the same inputs and are part of the benchmark runner.
*Identifier grep* ranks lines by the summed inverse document frequency of the
identifiers they share with the changed lines of the seed. *Token-clone
search* abstracts the identifiers and literals of the changed lines and ranks
equally tall code windows by the Dice similarity of their token bigrams; it
is clone search without anti-unification. Both are faster than siblint: a
median of 6 ms and 12 ms per diff on benchmark A, against 63 ms.

Grep's lead at ten candidates has a reason and a caveat. It matches on
identifiers alone, so it reaches sites whose syntax differs from the seed,
and it ranks them among many lines that merely mention the same names. And
the gold sites are, by the way the corpus is mined, sites that received a
token-identical edit, which favours systems that compare tokens. None of the
systems of section 5 was run on this corpus; the comparison is with these two
baselines only.

### 3.5 Ablations

The rows of the tables above that start with "siblint," each switch one
mechanism off.

- *Context ring.* Dropping it costs the most: recall@10 falls from 74.1% to
  62.4% on benchmark A and from 40.3% to 28.6% on benchmark B.
- *Consistent bindings* do not pay off on this corpus. Without them the rank
  metrics are the same on B and marginally higher on A (recall@10 74.6%, MRR
  0.688). The mechanism is what keeps a pattern from matching `f(a, b)` where
  the seed had `f(a, a)`; these cases do not reward it.
- *Transplant filter.* It removes candidates whose patch could not be built,
  some of them true sites. Without it recall@10 on A is 75.1%, and
  precision@10 is 29.7% instead of 30.4%.
- *Edit coalescing* changes what a patch contains more than where candidates
  rank. On A the rank metrics are the same except for MRR, 0.684 against
  0.685.
- *Hand-set weights* are the model before it was fitted. Fitting did not
  improve the ranking. On A the rank metrics are within a point of each
  other. On B, which the fit never saw, the hand-set weights have the site
  first for 18.2% of the cases instead of 16.9%, and among the first five for
  37.7% instead of 35.1%. What fitting bought is at the threshold: at 0.2 the
  hand-set weights report 11.68 candidates per diff at 16.8% precision on A,
  and 27.81 at 1.7% on B.

### 3.6 Calibration

The figures are cross-validated by project: every candidate is scored by a
model fitted on the other projects. Calibration error is the distance between
mean confidence and observed hit rate in ten bins of equal width, averaged
with each bin weighted by its size.

<!-- from-readme:calibration-summary -->
| candidates | model | number | hits | calibration error (%) | Brier score |
| --- | --- | ---: | ---: | ---: | ---: |
| pattern | hand-set weights | 44018 | 1533 | 12.3 | 0.0451 |
| pattern | fitted, held-out projects | 44018 | 1533 | 0.5 | 0.0203 |
| pattern | fitted, in sample | 44018 | 1533 | 0.7 | 0.0193 |
| parity | hand-set score | 432 | 112 | 62.0 | 0.5802 |
| parity | rescaled, held-out projects | 432 | 112 | 22.4 | 0.2148 |
<!-- /from-readme:calibration-summary -->

For pattern candidates the hand-set weights were not a probability: their
Brier score of 0.0451 is worse than always predicting the base rate, which
scores 0.0336. The fitted model has a calibration error of 0.5% and a Brier
score of 0.0203 on held-out projects, and 0.0193 in sample.

<!-- from-readme:calibration-reliability -->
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
<!-- /from-readme:calibration-reliability -->

The model is calibrated where most candidates are: 41,601 of the 44,018 have
a confidence below 0.1. Above 0.2 single bins are off by ten points and more,
too low between 0.2 and 0.5 and too high from 0.7 up. Candidates with a mean
confidence of 94.4% are hits 84.0% of the time.

Calibration of enumeration-parity candidates is poor. After rescaling, the
432 candidates have a calibration error of 22.4% and a Brier score of 0.2148,
which is worse than the 0.1920 that predicting their base rate scores. The
one factor puts them all near the same confidence, and the score separates
nothing.

What a threshold costs and buys, on benchmark A with held-out projects and
then on benchmark B with the model fitted on benchmark A:

<!-- from-readme:calibration-sweep -->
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
<!-- /from-readme:calibration-sweep -->

<!-- from-readme:calibration-sweep-b -->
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
<!-- /from-readme:calibration-sweep-b -->

On benchmark B confidence is far above the observed hit rate, because nearly
every candidate is a miss by construction. Two more limits apply everywhere.
The label makes confidence a lower bound on "this is a sibling". And the
model is fitted on snapshots of at most 24 files: in a whole repository a
pattern has more matches and confidence comes out lower. Calibration on whole
repositories has not been measured.

### 3.7 Performance

Index build time and check latency on three checkouts of different size:

<!-- from-readme:perf-environment -->
- 2026-12-30, siblint 0.1.0, Python 3.11.18, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39
- CPU: Intel(R) Xeon(R) Processor @ 2.10GHz (4 cores), 15.7 GiB RAM; one process
- a warm time is the median of 3 runs; the cold (no index on disk yet), no-cut-off and no-index times are one run; the files themselves are in the page cache
- times exclude interpreter start-up and grammar loading: `siblint --version` takes 71 ms here
<!-- /from-readme:perf-environment -->

<!-- from-readme:perf-index -->
| repository | commit | files | MiB | index build (s) | index refresh, nothing changed (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| flask | `49943b5a9441` | 83 | 0.6 | 0.34 | 4 |
| vuecore | `c1031d139e39` | 534 | 4.8 | 3.54 | 21 |
| cargo | `73d05cd19250` | 1264 | 10.5 | 6.24 | 61 |
<!-- /from-readme:perf-index -->

<!-- from-readme:perf-check -->
| repository | base | files changed | edits | candidates | cold (ms) | warm (ms) | warm, no cut-off (ms) | no index (ms) | patterns cut | files parsed, warm / no cut-off / no index |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| flask | HEAD~1 | 1 | 14 | 0 | 599 | 274 | 277 | 347 | 0 | 28 / 28 / 83 |
| flask | HEAD~10 | 18 | 42 | 17 | 1299 | 997 | 970 | 1013 | 0 | 83 / 83 / 83 |
| vuecore | HEAD~1 | 2 | 8 | 0 | 7277 | 5287 | 9276 | 3662 | 3 | 464 / 473 / 493 |
| vuecore | HEAD~10 | 19 | 74 | 7 | 12050 | 8268 | 35749 | 9361 | 21 | 493 / 493 / 493 |
| cargo | HEAD~1 | 1 | 2 | 0 | 8349 | 2243 | 6906 | 2305 | 2 | 353 / 1261 / 353 |
| cargo | HEAD~10 | 44 | 110 | 50 | 22756 | 16884 | 44704 | 20602 | 28 | 1365 / 1365 / 2522 |
<!-- /from-readme:perf-check -->

On the benchmark snapshots a check takes a median of 63 ms on benchmark A and
102 ms on benchmark B. On a large checkout it takes seconds. A warm check of
the last ten commits as one diff takes 8268 ms on vuecore and 16884 ms on
cargo; the first check after a clone, which builds the index, takes 12050 ms
and 22756 ms. Without the cut-off of section 2.4 the two warm checks take
35749 ms and 44704 ms and report the same candidates. The index does not pay
off in every row: for the last commit of vuecore the warm check (5287 ms) is
slower than the scan without an index (3662 ms, a single run). Single timings
vary between runs by tens of percent on this machine.

## 4 Limitations and threats to validity

**What siblint cannot find.** The same defect in different syntax: a seed
that replaces `del d[k]` does not match `d.__delitem__(k)`, and a seed that
changes `<` does not match a negated `>=`. Sites that need the fix for a
semantic reason: through an alias, in a subclass override, in a caller. Sites
in another language, in files that are not searched, and in files the diff
adds or deletes. Sites of an edit that the tree diff could not separate from
an unrelated edit in the same hunk. An edit inside a subtree that has an
identical twin in the same function is reported above the changed token, as
a larger pattern that is more specific than it needs to be
([`DESIGN.md`](DESIGN.md), section 3). Several hunks are never merged into one
pattern, and code inside Rust macro invocations has no expression structure
in the grammar, which weakens matching there.

**What it reports wrongly.** Code that has the same shape and is correct as
it is; idioms, which are ranked down and not removed; candidates from a part
of an edit; enumerations that leave a member out on purpose. At the default
threshold about half of the candidates on benchmark A are not sites the
author changed.

**Patches** are parsed, not type-checked or run. The incremental re-parse can
also count the errors of code that does not parse differently from a parse
from scratch: in 160,000 random splices the counts differed 75 times, all in
JavaScript, and never on whether there was an error at all. For a file that
already had syntax errors, that can keep or drop a transplant the other way.

**The two input modes differ.** `check --patch` on a tree the patch has not
been applied to and `check` on the working tree analyse different trees. Of
the 749 seeded runs of the corpus, 628 gave the same report both ways and 121
did not. The benchmarks run in the first mode.

**Threats to validity.**

- *Labels.* A hit is "the author changed it in this commit". Precision and
  confidence are lower bounds, by an amount this corpus cannot measure, and
  about a third of the audited benchmark B cases are not missed siblings.
- *Gold sites received a token-identical edit.* A sibling that needed a
  structurally different fix is invisible to the miner, so recall on this
  corpus overstates recall on siblings in general.
- *Selection.* Fix-like commit messages only, 22 projects, small edits.
  Commits that touch more than 12 supported files or 40 change blocks, and
  blocks longer than 8 lines, are dropped, as are 177 mined cases whose
  touched files exceed 100 kB in total. Two projects were skipped because
  their license could not be verified.
- *Small snapshots.* Every system searches at most 24 files, not a
  repository, and sees fewer distractors than in a real checkout.
- *In-sample figures.* The coefficients were fitted on benchmark A. Benchmark
  B was not used for fitting, but the default threshold was chosen from the
  sweep tables of both.
- *Sample sizes.* The audit covers 44 cases and benchmark B has 77. Parity
  candidates come from 16 cases, and three projects supply most of them.
- *Baselines.* Two simple baselines, written for this benchmark. No published
  tool was run.
- *Timing.* One machine. The cold, no-cut-off and no-index times are single
  runs.
- *Corpus exclusion.* Commits and repositories about security were excluded
  from mining by design, and no biology or chemistry project is mined. The
  numbers say nothing about how siblint does on security fixes.

## 5 Related work

**Tree differencing.** GumTree [1] computes edit scripts at the granularity
of the abstract syntax tree, including move actions, and aims at scripts that
are short and close to the intent of the developer. siblint uses its matching
phases and departs from it in the script (section 2.2), because its edits
have to be searched for and transplanted, not read.

**Generalization.** Cerna and Kutsia [2] survey anti-unification and its
applications and give a framework for categorizing them. siblint uses the
degenerate case of one example and makes up for the missing second example
with the before/after pair. The ordinary generalization of two examples is
implemented, and used for tests and explanations only.

**Systematic edits from examples.** SYDIT [3] is the closest in input. From
one example edit it generates a context-aware, abstract edit script and
applies it to new locations. The script abstracts variable, method and type
names, as siblint's holes do, and it keeps the unchanged statements on which
the edit is control and data dependent, a dependence analysis siblint does
not have. LASE [4] goes further: it learns the script from multiple examples,
identifies the edit locations with it and transforms them. Its authors report
that scripts created from only one example produce too many false positives,
false negatives, or both. siblint takes that cost, because a diff under
review is one example, and it reports ranked candidates with a confidence
instead of applying edits. Refazer [5] learns program transformations from
example edits by programming-by-example synthesis over a domain-specific
language of transformations, and ranks what it synthesizes. That is more
expressive than matching one pattern.

**Fix patterns from history.** Getafix [6] learns fix patterns from past
human-written fixes, with a hierarchical clustering that orders patterns from
general to specific, and uses the context of a code change to rank candidate
fixes for bugs that a static analyzer has reported. Revisar [7] discovers
common Java edit patterns in the revision histories of repositories by
clustering edits, for the designers of code analyzers to turn into quick
fixes. Both generalize over many past changes, which one diff cannot replace.
siblint uses no history. Its input is the diff, and its only fitted part is
the confidence model, not the matching.

**Clones and inconsistent copies.** CP-Miner [8] uses data mining to identify
copy-pasted code in large software and detects copy-paste related bugs.
DECKARD [9] characterizes subtrees as numerical vectors and clusters them to
find similar subtrees; it is language independent given a grammar and was
evaluated on code bases that include the Linux kernel and the JDK. Both
search a whole code base for similar code, at a scale siblint has not been
measured at. siblint searches only for the code one edit rewrote. Its
token-clone baseline is a small stand-in for this family and not one of these
tools.

**How much is findable.** Park et al. [10] studied bugs that were fixed more
than once. They found that a significant portion of resolved bugs involve
more than one fix attempt, and that only a very small portion of
supplementary patches have content similar to their initial patch, so the
locations of supplementary changes cannot be predicted by clone analysis
alone. siblint addresses that small portion: benchmark B contains, by
construction, only follow-ups that repeat the edit.

**Written patterns.** With Coccinelle [11] a developer writes a semantic
patch, a transformation in a language based on patch syntax, and the tool
applies it across Linux device drivers. A written semantic patch states what
matters. siblint has to infer it from one hunk and needs nothing written.

siblint differs from this work in that it generalizes from a single example,
is deterministic, uses no learned model for matching, and checks the sites a
diff did not touch when the diff is reviewed. It gives up what multiple
examples, history, dependence analysis and written patterns provide. For
parsing it relies on tree-sitter [12]; its code-scanning output follows
SARIF [13].

## References

1. Jean-Rémy Falleri, Floréal Morandat, Xavier Blanc, Matias Martinez and
   Martin Monperrus. Fine-grained and accurate source code differencing.
   International Conference on Automated Software Engineering (ASE), 2014.
   <https://doi.org/10.1145/2642937.2642982>; open copy
   <https://hal.science/hal-01054552>.
2. David M. Cerna and Temur Kutsia. Anti-unification and Generalization: A
   Survey. IJCAI 2023, Survey Track. <https://arxiv.org/abs/2302.00277>.
3. Na Meng, Miryung Kim and Kathryn S. McKinley. Systematic editing:
   generating program transformations from an example. ACM SIGPLAN Conference
   on Programming Language Design and Implementation (PLDI), 2011.
   <https://doi.org/10.1145/1993498.1993537>.
4. Na Meng, Miryung Kim and Kathryn S. McKinley. Lase: Locating and applying
   systematic edits by learning from examples. International Conference on
   Software Engineering (ICSE), 2013.
   <https://doi.org/10.1109/ICSE.2013.6606596>.
5. Reudismam Rolim, Gustavo Soares, Loris D'Antoni, Oleksandr Polozov, Sumit
   Gulwani, Rohit Gheyi, Ryo Suzuki and Bjoern Hartmann. Learning Syntactic
   Program Transformations from Examples. arXiv:1608.09000, 2016.
   <https://arxiv.org/abs/1608.09000>.
6. Johannes Bader, Andrew Scott, Michael Pradel and Satish Chandra. Getafix:
   Learning to Fix Bugs Automatically. arXiv:1902.06111, 2019.
   <https://arxiv.org/abs/1902.06111>.
7. Reudismam Rolim, Gustavo Soares, Rohit Gheyi, Titus Barik and Loris
   D'Antoni. Learning Quick Fixes from Code Repositories. arXiv:1803.03806,
   2018. <https://arxiv.org/abs/1803.03806>.
8. Zhenmin Li, Shan Lu, Suvda Myagmar and Yuanyuan Zhou. CP-Miner: A Tool for
   Finding Copy-paste and Related Bugs in Operating System Code. 6th
   Symposium on Operating Systems Design and Implementation (OSDI), 2004.
   <https://www.usenix.org/conference/osdi-04/cp-miner-tool-finding-copy-paste-and-related-bugs-operating-system-code>.
9. Lingxiao Jiang, Ghassan Misherghi, Zhendong Su and Stéphane Glondu.
   DECKARD: Scalable and Accurate Tree-Based Detection of Code Clones.
   International Conference on Software Engineering (ICSE), 2007.
   <https://doi.org/10.1109/ICSE.2007.30>.
10. Jihun Park, Miryung Kim, Baishakhi Ray and Doo-Hwan Bae. An empirical
    study of supplementary bug fixes. IEEE Working Conference on Mining
    Software Repositories (MSR), 2012.
    <https://doi.org/10.1109/MSR.2012.6224298>.
11. Yoann Padioleau, Julia L. Lawall, René Rydhof Hansen and Gilles Muller.
    Documenting and automating collateral evolutions in Linux device drivers.
    European Conference on Computer Systems (EuroSys), 2008.
    <https://doi.org/10.1145/1352592.1352618>.
12. Tree-sitter documentation, Introduction.
    <https://tree-sitter.github.io/tree-sitter/>.
13. Static Analysis Results Interchange Format (SARIF) Version 2.1.0. Edited
    by Michael C. Fanning and Laurence J. Golding. OASIS Standard, 27 March
    2020. <https://docs.oasis-open.org/sarif/sarif/v2.1.0/os/sarif-v2.1.0-os.html>.
