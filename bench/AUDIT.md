# Hand audit of the mined benchmark cases

The miner decides mechanically what counts as "the same edit at several sites". This file
records what a person found when reading a sample of what it produced.

## Sample

`python bench/mine.py audit` prints the sample: 30 of the 242 frozen Benchmark A cases and
14 of the 77 frozen Benchmark B cases, drawn with the miner's fixed seed (20261230) from the
case files under `bench/fixtures/cases`. All 44 were read in full (every removed and added
line of every site, and the commit subjects) on 2026-12-30.

Two questions were asked of each case:

1. **Sibling?** Are the sites really instances of one edit, so that a reviewer would want
   the others pointed out when shown one of them?
2. **Kind.** What was the commit doing at these sites: `fix` (a behaviour fix in product
   code), `test fix` (the tests themselves were wrong or leaky), `expectation` (expected
   values updated after a behaviour change), `refactor` (including library migrations),
   `rename`, `typing` (annotations only) or `feature`.

## Benchmark A: multi-site fixes

| case | language | sites | sibling? | kind | what the edit is |
| --- | --- | ---: | --- | --- | --- |
| A-clap-50f4018dcf-1 | rust | 2 | yes | expectation | `assert_eq!(.. None)` becomes `assert!(matches!(.. ExpectedOne))` in two tests |
| A-eslint-74124c2028-1 | javascript | 2 | yes | rename | local `isFixable` renamed, at its definition and its one use |
| A-etcd-04ed940e19-1 | go | 3 | yes | rename | `node` becomes `host` in three log calls |
| A-etcd-b4d54922eb-1 | go | 2 | yes | test fix | `profile: tp.Profile` added to two struct literals |
| A-flask-329c32b916-1 | python | 2 | yes | test fix | `user_agent.string` becomes `str(user_agent)` |
| A-httpx-f653b2f0cf-1 | python | 2 | yes | refactor | `brotli.compress(body)` replaced by a literal in two tests |
| A-hugo-a3701e0931-1 | go | 6 | yes | refactor | expected types changed for a TOML library migration |
| A-nushell-d323ac3edc-1 | rust | 7 | yes | fix | stray `* 1000` removed from seven memory figures |
| A-prometheus-8ca50b8d12-1 | go | 2 | yes | fix | missing `!= nil` guard added in two loops |
| A-prometheus-9d0058a09e-1 | go | 2 | yes | test fix | listen-address flag added to two spawned commands |
| A-prometheus-a280b6c2da-1 | go | 5 | yes | refactor | explicit return values become bare `return` |
| A-prometheus-bb70370d72-3 | go | 2 | yes | fix | `var created bool` added in two parallel functions (fragment of a larger fix) |
| A-prometheus-d41e5a5582-2 | go | 2 | yes | expectation | expected string `by(` becomes `by (` |
| A-pytest-ed83efaf4b-1 | python | 4 | yes | test fix | four `monkeypatch.setattr` calls wrapped in `monkeypatch.context()` |
| A-rclone-c5112be66b-2 | go | 2 | yes | feature | `links:` field added to two archive backends |
| A-rich-5e8da24c4e-1 | python | 2 | yes | typing | `PathLike` becomes `PathLike[str]` |
| A-rich-a760ecaf31-1 | python | 2 | yes | typing | `return` becomes `return None` |
| A-rich-f15dc3ea0b-1 | python | 4 | yes | test fix | `@skip_pypy3` added to four tests |
| A-ripgrep-9d62eb997a-2 | rust | 6 | yes | refactor | `CRLF(ref m) => m.f(a, b),` arm removed from six matches |
| A-ripgrep-9d62eb997a-3 | rust | 2 | yes | refactor | the same arm with no arguments, removed from two more matches |
| A-scrapy-6fd94fdcb3-3 | python | 2 | yes | test fix | missing `spider_closed` call added to two tests |
| A-scrapy-764a9d47bb-1 | python | 2 | yes | typing | return annotation of two generator functions corrected |
| A-scrapy-cadb0dd707-3 | python | 2 | yes | fix | two overridable methods now raise `NotImplementedError` |
| A-tokio-3cc616877d-1 | rust | 7 | yes | feature | `#[track_caller]` added to seven public functions |
| A-tokio-68b02db154-1 | rust | 3 | yes | fix | new argument passed at three call sites of `reset` |
| A-tokio-97d06ae1a6-2 | rust | 5 | yes | fix | `Pending`/`Ready` qualified with their full path inside two macros |
| A-vite-377d0be5cf-1 | typescript | 2 | yes | fix | condition `!isNodeModules` becomes `isProjectFile` twice |
| A-vite-ba43c29a79-1 | typescript | 2 | yes | expectation | expected file count 13 becomes 12 in two specs |
| A-vite-eef9da13d0-2 | typescript | 2 | yes | expectation | expected file count 20 becomes 22 in two specs |
| A-vuecore-d1181ad692-1 | javascript | 2 | yes | fix | two assignments routed through a new helper |

Result: **30 of 30** cases are real sibling sets. Requiring an equal token delta inside one
commit leaves little room for coincidence.

By kind: 8 fixes in product code, 6 fixes to tests, 4 expectation updates, 5 refactors,
3 typing changes, 2 renames, 2 features. So **14 of 30 (47%)** are behaviour fixes in the
sense the benchmark is named after; the other 16 are consistent multi-site edits of other
kinds. Finding the remaining sites is the same task either way, but the corpus is "multi-site
edits in fix-labelled commits", not "multi-site bug fixes".

## Benchmark B: follow-up fixes

| case | language | days apart | missed sibling? | what links the two commits |
| --- | --- | ---: | --- | --- |
| B-cargo-a226ce1719-6d6b6089fc-1 | rust | 233 | no | `#[tracing::instrument(skip_all)]` added to another module much later; an idiom, not an omission |
| B-cargo-e84fd16caa-448c437ef0-1 | rust | 50 | yes | the same jobserver hand-over added at a second place in the same file |
| B-eslint-3caf51487d-509f753950-1 | javascript | 0 | yes | two rules given the same `v`-flag parser option in parallel commits |
| B-networkx-416c3e26da-084e8148d8-2 | python | 114 | yes | digraph connectivity fix repeated for the approximate variant |
| B-nushell-cd381b74e0-af77bc60e2-1 | rust | 125 | no | both commits insert `Ok(())`; unrelated code |
| B-prettier-e977d65b19-3fd32a0258-2 | javascript | 29 | yes | `parts.push(x)` becomes `parts.push(x, "")` for the same printer invariant in another language printer |
| B-prometheus-dd9f96b893-1d45c418a5-1 | typescript | 86 | yes | `placement` prop added to the sibling tooltip component |
| B-pytest-3128080806-4038752bf3-1 | python | 10 | yes | `pytest.X` shortened to `X` on lines of the same file that the first commit left |
| B-pytest-3128080806-4038752bf3-3 | python | 10 | yes | same pair, a three-name variant of the same edit |
| B-rclone-468eccb122-7723091be9-1 | go | 25 | no | both remove an `int(...)` conversion, for unrelated reasons |
| B-rclone-d6ba60c04d-48a8bfa6b3-1 | go | 1 | yes | `options...` not forwarded: fixed in one backend, then in the shared copy path |
| B-rclone-f4cd80a535-fa43f10af2-1 | go | 0 | yes | `Call` becomes `CallNoRetry` in a second backend with the same upload bug |
| B-tokio-3c8d8e60ca-ee8d4d1b05-1 | rust | 83 | no | `#[allow(dead_code)]` added again for a different compiler warning |
| B-vite-9ee7234388-5280908972-1 | javascript | 216 | no | `minify: false` removed from two playground configs for different reasons |

Result: **9 of 14 (64%)** are follow-ups a reviewer would call a missed sibling of the first
commit. **5 of 14 (36%)** are coincidences: the later commit happens to make a token-identical
edit for its own reasons. No system should be expected to flag those, so the Benchmark B
numbers have a ceiling well below 100%: about two thirds, if the sample is representative
(with 14 cases the uncertainty is large; a 95% Wilson interval for the genuine share is
roughly 39% to 84%).

## False-positive patterns of the miner

1. **The fix filter is lexical.** A commit passes when its message contains a word such as
   "fix". That admits `fix typing`, `Fix review comments`, and feature commits whose body
   says "Fixes #123". 16 of the 30 audited A cases are not behaviour fixes.
2. **Small renames.** A local variable renamed at its definition and one use makes a
   two-site case. The rename guard only fires when a name changes in more than six blocks.
3. **Expectation updates.** The same expected value changed in several tests is a multi-site
   edit that needs no search: the failing tests name the sites.
4. **Fragmentation.** Equality of token deltas splits one logical edit when its sites differ
   in arity or shape. The two ripgrep cases above are one removal of a match arm across
   eight sites, mined as a six-site and a two-site case. For either case the other fragment
   is not gold, so a system that finds those sites is charged with false positives. This
   deflates precision for every system and cannot be seen from the numbers alone.
5. **Idioms repeat (Benchmark B).** Short, common edits (`Ok(())`, an attribute, removing a
   conversion or an option) recur within a year by chance. All five coincidental B cases
   are of this kind, and three of them are more than 120 days apart.

## Biases of the corpus as a whole

* Only siblings that received a *token-identical* edit (up to renaming) are in the gold
  sets. A sibling that needed a structurally different fix is invisible to the miner, so
  recall on this corpus overstates recall on siblings in general, and it favours systems
  that compare tokens.
* Cases whose touched files exceed 100 kB in total are dropped (177 mined cases), as are
  commits touching more than 12 supported files or 40 change blocks and blocks longer than
  8 lines. Large files and sweeping commits are under-represented.
* A frozen case contains the touched files and some neighbours, not the repository. Every
  system sees fewer distractors than it would in a real checkout.
* Subject matter: none of the 44 audited cases concerns security, cryptography or
  authentication, in keeping with the exclusion the miner enforces on commit messages and
  paths, and no project in the corpus is a biology or chemistry project.

## What this means for the results

* Benchmark A recall can be read as stated: the gold sites are real siblings.
* Benchmark A precision is a lower bound (fragmentation, and true siblings the commit did
  not touch).
* Benchmark B rates should be read against a ceiling of roughly two thirds, not 100%.
