# JSON report format

`siblint check --format json` writes one JSON document to standard output. This page is
the reference for that document at **schema version 1.0**.

A JSON Schema (draft 2020-12) for the same document is in
[`schema/siblint-report-1.0.schema.json`](schema/siblint-report-1.0.schema.json).

Contents: [conventions](#conventions), [document](#document), [candidate](#candidate),
[stable ids](#stable-ids), [analyses](#analyses), [location](#location), [seed](#seed),
[binding](#binding), [skipped](#skipped), [example](#example), [exit codes](#exit-codes),
[compatibility](#compatibility), [other output formats](#other-output-formats).

## Conventions

- The document is UTF-8 without a byte order mark. Characters outside ASCII are written
  as they are, not as `\u` escapes. The output is indented by two spaces and ends with a
  newline; neither is significant.
- **Bytes that are not UTF-8.** A file name, or a line of a `patch`, can contain bytes
  that are not valid UTF-8. Each such byte is written as the JSON escape of a lone
  surrogate, `\udc80` to `\udcff` for the bytes 0x80 to 0xFF (the `surrogateescape`
  convention of Python). These are the only `\u` escapes for characters outside ASCII in
  the output, and a consumer that needs the exact bytes maps them back; in Python,
  `value.encode("utf-8", "surrogateescape")`.
- Every field on this page is always present. `patch` is the only field that can be
  `null`.
- **Lines** are 1-based. A line span includes both its first and its last line.
- **Columns** are 0-based and count bytes of the UTF-8 encoded line, not characters: a
  tab is one column and a character outside ASCII is two to four. A column span is
  half-open: the end column is one past the last byte.
- **Byte offsets** are 0-based, count from the start of the file, and are half-open in
  the same way.
- **Paths** are relative to the repository root and use `/` as the separator on every
  platform.
- **Numbers** are finite. `confidence` and the values of `features` and `stats` are
  rounded to four decimal places.
- The order of the keys of an object is not significant. The order of an array is, and
  is described with the array.

## Document

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | string | Version of this format as `MAJOR.MINOR`; `"1.0"` for the format described here. See [compatibility](#compatibility). |
| `tool` | object | The program that wrote the document. `name` (string) is always `"siblint"`; `version` (string) is the version of the siblint release. |
| `candidates` | array of [candidate](#candidate) | The sibling sites the diff did not touch, in rank order: highest `confidence` first. Candidates below the confidence threshold of the run, or beyond its limit on the number of candidates, are not reported. The array can be empty. |
| `skipped` | array of [skipped](#skipped) | Changed files and edits the analysis could not use. Their order carries no meaning. |
| `stats` | object, string to number | Counters and timings of the run, by name. The keys are informative: they exist for logs and debugging and may change between minor versions. |

## Candidate

One site that the diff did not touch and that probably needs the same change as a site
it did touch.

| Field | Type | Meaning |
| --- | --- | --- |
| `id` | string | Stable identifier, `SIB-` and 12 lowercase hexadecimal digits. See [stable ids](#stable-ids). |
| `analysis` | string | The analysis that produced the candidate: `"pattern"` or `"parity"`. See [analyses](#analyses). |
| `location` | [location](#location) | Where the candidate is. |
| `snippet` | string | The complete source line or lines that the span of `location` lies on, without their common indentation and without a trailing newline. The span itself can be narrower than a line, for example a single operator. Bytes that are not valid UTF-8 appear as U+FFFD. |
| `confidence` | number | Fitted probability, from 0 to 1, that the author of the change would have changed this site too. The model is fitted on the benchmark; the README section "Confidence" shows how reliable it is. |
| `message` | string | One-line summary for display. |
| `seed` | [seed](#seed) | The edit in the diff that the candidate was derived from. |
| `bindings` | array of [binding](#binding) | What each hole of the seed's pattern stands for at the seed and at the candidate, in hole order. Empty when the analysis binds no holes. |
| `evidence` | array of string | Reasons for the candidate in prose, most important first. |
| `features` | object, string to number | The values the confidence was computed from, by feature name. The keys are informative and may change between minor versions. |
| `patch` | string or `null` | A unified diff that makes the seed's change at this site, or `null` when siblint has none to offer. The diff changes only the file named by `location.path`. |

`message` and `evidence` are written for people. Their wording can change in any
release; do not parse them.

### Stable ids

An id is `SIB-` followed by the first 12 hexadecimal digits of SHA-256 over these five
parts, each encoded as UTF-8 and followed by one zero byte:

1. the analysis name,
2. the fingerprint of the generalized edit (`seed.pattern_id`),
3. the path of the file,
4. `snippet` with every run of whitespace collapsed to one space, and
5. the ordinal of the site: the number of earlier sites in that file, from the top, that
   the same pattern matches with the same collapsed snippet. Sites the diff itself changed
   are not counted. Sites that are matched but not reported are, so an id does not depend
   on `--min-confidence`, `--max-candidates` or the transplant filter.

A character that UTF-8 cannot encode (the lone surrogate that stands for a byte of a
non-UTF-8 file name) is hashed as `?`.

Line numbers are not part of it. An id therefore survives unrelated edits that only move
the code, and changes when the code of the candidate or the seed edit changes.

The same id identifies the candidate in every output format and is the argument of
`siblint explain`.

## Analyses

### Pattern analysis

`"analysis": "pattern"`. Each edit in the diff is generalized into a structural pattern:
the syntax that the edit rewrote or deleted is kept as it is, and the names and literals
around it become typed holes. A candidate is code elsewhere in the repository that
matches the pattern and that the diff left unchanged.

For these candidates `seed` holds the edit and its generalization, `bindings` says what
each hole stands for, and `patch`, when it is not `null`, is the seed's edit transplanted
to the candidate.

### Parity analysis

`"analysis": "parity"`. An enumeration site is a construct that lists the members of a
family: the arms of a `match` or `switch`, a chain of tests on one subject, the keys of
a map literal, the members of an enum. When the diff adds or removes a member at one
site, the other sites that enumerate the same family are expected to follow. A candidate
is such a site that lacks an added member or still has a removed one.

For these candidates `seed` describes the enumeration site the diff changed, `bindings`
is empty and `patch` is `null`: siblint cannot know what a missing arm should do.

## Location

A span of source text in a file of the checked repository.

| Field | Type | Meaning |
| --- | --- | --- |
| `path` | string | Path of the file, relative to the repository root. |
| `start_line` | integer | Line of the first byte. 1-based. |
| `end_line` | integer | Line of the last byte. 1-based, inclusive. |
| `start_col` | integer | Byte column of the first byte within `start_line`. 0-based. |
| `end_col` | integer | Byte column one past the last byte. 0-based. |
| `start_byte` | integer | Byte offset of the first byte from the start of the file. 0-based. |
| `end_byte` | integer | Byte offset one past the last byte. 0-based. `end_byte - start_byte` is the length of the span in bytes. |

For the statement `response = http.get(endpoint)` on line 58, indented by eight spaces,
the location has `start_line` 58, `end_line` 58, `start_col` 8 and `end_col` 37.

## Seed

The edit in the diff that a candidate was derived from. Candidates with the same
`pattern_id` share one seed.

| Field | Type | Meaning |
| --- | --- | --- |
| `path` | string | Path of the edited file as it was named before the change, relative to the repository root. |
| `start_line` | integer | First line of the edited code in the file as it was before the change. 1-based. |
| `end_line` | integer | Last line of the edited code in the file as it was before the change. 1-based, inclusive. |
| `before` | string | The edited code before the change. |
| `after` | string | The edited code after the change. |
| `pattern` | string | The generalized `before`: the code with each hole written as `$1`, `$2`, and so on. |
| `replacement` | string | The generalized `after`, written with the holes of `pattern`. |
| `pattern_id` | string | Fingerprint of the generalized edit. It is the same in every run for the same edit, and is one of the inputs of the candidate [id](#stable-ids). |

An edit that only inserts code has an empty `before`; its two line numbers are equal and
give the line of the insertion point. An edit that only deletes code has an empty
`after`.

For a [parity](#parity-analysis) candidate the four text fields describe members rather
than code: `before` and `after` are the member sets of the changed enumeration site,
`pattern` names the kind of construct and its family, and `replacement` lists the
members added and removed.

In both analyses `pattern` and `replacement` are for display. How they are laid out is
not part of the format.

## Binding

What one hole of the seed's pattern stands for.

| Field | Type | Meaning |
| --- | --- | --- |
| `hole` | string | Name of the hole as it appears in `pattern` and `replacement`: `$` and a positive number. |
| `kind` | string | Syntax node kind that the hole was generalized from, as the grammar of the language names it, for example `identifier`. |
| `seed` | string | The text the hole stands for at the seed. |
| `site` | string | The text the hole bound to at the candidate. Long texts are abbreviated. |
| `widened` | boolean | `true` if the hole bound a whole subtree at the candidate instead of a single name or literal. Such a match is looser than an exact one. |

## Skipped

A changed file, or one edit in it, that the analysis could not use.

| Field | Type | Meaning |
| --- | --- | --- |
| `path` | string | Path of the file, relative to the repository root. |
| `reason` | string | Short code for the reason, for example `binary` or `too_large`. The set of codes is open: treat a code you do not know as opaque. |
| `detail` | string | More about the reason, for display. Can be empty. |

## Example

```json
{
  "schema_version": "1.0",
  "tool": {
    "name": "siblint",
    "version": "0.1.0"
  },
  "candidates": [
    {
      "id": "SIB-91b2d4af068e",
      "analysis": "pattern",
      "location": {
        "path": "src/client/orders.py",
        "start_line": 58,
        "end_line": 58,
        "start_col": 8,
        "end_col": 37,
        "start_byte": 1412,
        "end_byte": 1441
      },
      "snippet": "response = http.get(endpoint)",
      "confidence": 0.8312,
      "message": "possible missed sibling: has the same shape as code this diff rewrote at src/client/users.py:41",
      "seed": {
        "path": "src/client/users.py",
        "start_line": 41,
        "end_line": 41,
        "before": "resp = session.get(url)",
        "after": "resp = session.get(url, timeout=TIMEOUT)",
        "pattern": "$1 = $2.get($3)",
        "replacement": "$1 = $2.get($3, timeout=TIMEOUT)",
        "pattern_id": "9c1f0a6be2d4"
      },
      "bindings": [
        {
          "hole": "$1",
          "kind": "identifier",
          "seed": "resp",
          "site": "response",
          "widened": false
        },
        {
          "hole": "$2",
          "kind": "identifier",
          "seed": "session",
          "site": "http",
          "widened": false
        },
        {
          "hole": "$3",
          "kind": "identifier",
          "seed": "url",
          "site": "endpoint",
          "widened": false
        }
      ],
      "evidence": [
        "contains the 1 syntax node(s) the edit rewrote or deleted",
        "3 of 3 holes bound, 0 to the same text as the seed"
      ],
      "features": {
        "bind_same": 0.0,
        "proximity": 0.7,
        "transplant": 1.0
      },
      "patch": "--- a/src/client/orders.py\n+++ b/src/client/orders.py\n@@ -58 +58 @@\n-        response = http.get(endpoint)\n+        response = http.get(endpoint, timeout=TIMEOUT)\n"
    }
  ],
  "skipped": [
    {
      "path": "src/client/schema_pb2.py",
      "reason": "too_large",
      "detail": "changed file exceeds max_file_size"
    }
  ],
  "stats": {
    "edits": 1.0,
    "seconds_total": 0.2143
  }
}
```

## Exit codes

`siblint check` exits with one of:

| Code | Meaning |
| --- | --- |
| 0 | Clean: the check completed and no candidate is at or above the confidence threshold. |
| 1 | The check completed and at least one candidate is at or above the confidence threshold. |
| 2 | Usage error or internal error. |

A document written with exit code 0 or 1 is complete, and its `candidates` array is
empty exactly when the code is 0. With 2 there is no report: do not parse standard
output.

## Compatibility

`schema_version` is `MAJOR.MINOR`.

- An additive change bumps the minor version: a new field on any object of the document.
- Removing a field, or changing the type, the unit or the meaning of a field, bumps the
  major version.

A consumer written for 1.0 therefore keeps working with every 1.x document as long as it
ignores fields it does not know, and should refuse a document with a different major
version.

The following can change in a minor version, because they are informative:

- the keys of `features` and of `stats`;
- the `reason` codes of `skipped`.

The schema file describes version 1.0 exactly and rejects unknown fields. Each later
version has a schema file of its own, named after the version; validate a document
against the schema that matches its `schema_version`.

## Other output formats

The other formats of `siblint check` are views of this document and are not versioned by
`schema_version`.

- `--format sarif` writes a SARIF 2.1.0 log with one result per candidate. The candidate
  `id` is the value of `partialFingerprints["siblint/v1"]`. The rule is `sibling-site`
  for the pattern analysis and `enum-parity` for the parity analysis; the level is
  `warning` from confidence 0.5 and `note` below. `confidence`, `analysis`, `patternId`,
  `bindings`, `evidence` and `patch` are in the property bag of the result, and the seed
  is its related location. Regions use SARIF's 1-based columns.
- `--format github` writes one GitHub Actions annotation per candidate, with the `id` in
  its title.
- `--format text` is for reading in a terminal and can change in any release.
