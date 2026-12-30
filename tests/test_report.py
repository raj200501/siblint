"""Tests for the output formatters in :mod:`siblint.report`.

The JSON format is checked against ``docs/schema`` with a small validator that
implements exactly the JSON Schema keywords the schema file uses, and the
schema reference in ``docs/SCHEMA.md`` is checked against the schema file, so
the model, the schema and the prose cannot drift apart unnoticed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, unquote_to_bytes

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from siblint.model import (
    SCHEMA_VERSION,
    Binding,
    Candidate,
    Location,
    Report,
    Seed,
    Skipped,
)
from siblint.report import (
    FORMATS,
    render,
    render_explain,
    render_github,
    render_json,
    render_sarif,
    render_text,
)

DOCS = Path(__file__).resolve().parents[1] / "docs"
SCHEMA_PATH = DOCS / "schema" / f"siblint-report-{SCHEMA_VERSION}.schema.json"
SCHEMA: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
SCHEMA_DOC = (DOCS / "SCHEMA.md").read_text(encoding="utf-8")

SGR = re.compile(r"\x1b\[[0-9;]*m")
# Everything a terminal could act on; newline and tab are the two controls kept.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# -- fixtures ------------------------------------------------------------------

PATCH = (
    "--- a/src/io/reader.py\n"
    "+++ b/src/io/reader.py\n"
    "@@ -41,3 +41,3 @@\n"
    " def load(self, size):\n"
    "-    k = read(self.data, size)\n"
    "+    k = read(self.data, size, timeout=T)\n"
    "     use(self.data, k)\n"
)

PATTERN_SEED = Seed(
    path="src/io/writer.py",
    start_line=17,
    end_line=18,
    before="n = read(buf, size)\nuse(buf, n)",
    after="n = read(buf, size, timeout=T)\nuse(buf, n)",
    pattern="$2 = read($1, size)\nuse($1, $2)",
    replacement="$2 = read($1, size, timeout=T)\nuse($1, $2)",
    pattern_id="a1b2c3d4e5f6",
)

# The span starts after four columns of indentation, so the second line of the
# snippet still carries the indentation the first one lost.
PATTERN_CANDIDATE = Candidate(
    id="SIB-3f9a1c0b77de",
    analysis="pattern",
    location=Location(
        path="src/io/reader.py",
        start_line=42,
        end_line=43,
        start_col=4,
        end_col=21,
        start_byte=1024,
        end_byte=1071,
    ),
    snippet="k = read(self.data, size)\n    use(self.data, k)",
    confidence=0.8749,
    message="possible missed sibling: same shape as code this diff rewrote at src/io/writer.py:17",
    seed=PATTERN_SEED,
    bindings=(
        Binding(hole="$1", kind="identifier", seed="buf", site="self.data", widened=True),
        Binding(hole="$2", kind="identifier", seed="n", site="k"),
    ),
    evidence=(
        "contains the 2 syntax node(s) the edit rewrote or deleted",
        "2 of 2 holes bound, 0 to the same text as the seed",
    ),
    features={"ring_sim": 0.75, "bind_same": 0.0, "shared_keys": 12.0},
    patch=PATCH,
)

PARITY_CANDIDATE = Candidate(
    id="SIB-0c4d5e6f7a8b",
    analysis="parity",
    location=Location(
        path="src/proto/codec.py",
        start_line=88,
        end_line=96,
        start_col=0,
        end_col=27,
        start_byte=4000,
        end_byte=4227,
    ),
    snippet="match kind:\n" + "\n".join(f"    case Kind.K{i}: return {i}" for i in range(8)),
    confidence=0.41,
    message="enumeration parity: this match lacks key Kind.TRACE",
    seed=Seed(
        path="src/proto/kinds.py",
        start_line=5,
        end_line=5,
        before="{K0, K1, K2}",
        after="{K0, K1, K2, TRACE}",
        pattern="enum over {K0, K1, K2}",
        replacement="+TRACE",
        pattern_id="ffee00112233",
    ),
    evidence=("shares 3 of 3 keys with the changed enum",),
    features={"key_overlap": 1.0},
)

REPORT = Report(
    candidates=(PATTERN_CANDIDATE, PARITY_CANDIDATE),
    skipped=(Skipped("src/gen/schema_pb2.py", "too_large", "changed file exceeds max_file_size"),),
    stats={"seconds_total": 0.25, "edits": 2.0},
    tool_version="0.1.0",
)
EMPTY = Report(candidates=())

TEXT = """\
src/io/reader.py:42:5  SIB-3f9a1c0b77de  confidence 0.87  [pattern]
  possible missed sibling: same shape as code this diff rewrote at src/io/writer.py:17
    k = read(self.data, size)
    use(self.data, k)
  because:
    - contains the 2 syntax node(s) the edit rewrote or deleted
    - 2 of 2 holes bound, 0 to the same text as the seed
  bindings: $1: buf -> self.data*, $2: n -> k
  seed: src/io/writer.py:17
  patch:
    --- a/src/io/reader.py
    +++ b/src/io/reader.py
    @@ -41,3 +41,3 @@
     def load(self, size):
    -    k = read(self.data, size)
    +    k = read(self.data, size, timeout=T)
         use(self.data, k)

src/proto/codec.py:88:1  SIB-0c4d5e6f7a8b  confidence 0.41  [parity]
  enumeration parity: this match lacks key Kind.TRACE
    match kind:
        case Kind.K0: return 0
        case Kind.K1: return 1
        case Kind.K2: return 2
        case Kind.K3: return 3
        case Kind.K4: return 4
    ...
  because:
    - shares 3 of 3 keys with the changed enum
  seed: src/proto/kinds.py:5

2 candidates (1 pattern, 1 parity); 1 edit skipped
"""

EXPLAIN = """\
id:          SIB-3f9a1c0b77de
analysis:    pattern
location:    src/io/reader.py:42:5 (lines 42-43)
confidence:  0.8749
message:     possible missed sibling: same shape as code this diff rewrote at src/io/writer.py:17

features:
  bind_same     0.0000
  ring_sim      0.7500
  shared_keys  12.0000

candidate:
    k = read(self.data, size)
    use(self.data, k)

seed edit: src/io/writer.py:17 (lines 17-18)
  before:
    n = read(buf, size)
    use(buf, n)
  after:
    n = read(buf, size, timeout=T)
    use(buf, n)

pattern (id a1b2c3d4e5f6):
    $2 = read($1, size)
    use($1, $2)

replacement:
    $2 = read($1, size, timeout=T)
    use($1, $2)

bindings:
  hole  kind        seed  site       widened
  $1    identifier  buf   self.data  yes
  $2    identifier  n     k          no

evidence:
  - contains the 2 syntax node(s) the edit rewrote or deleted
  - 2 of 2 holes bound, 0 to the same text as the seed

patch:
    --- a/src/io/reader.py
    +++ b/src/io/reader.py
    @@ -41,3 +41,3 @@
     def load(self, size):
    -    k = read(self.data, size)
    +    k = read(self.data, size, timeout=T)
         use(self.data, k)
"""


def one(candidate: Candidate) -> Report:
    return Report(candidates=(candidate,))


# -- generated reports ---------------------------------------------------------

# Biased towards the characters the formats have to escape, among them an
# escaped byte of a non-UTF-8 file name and half a surrogate pair.
_CHARS = st.one_of(
    st.sampled_from("ab1 \t\n\r\x00\x1b\x7f\x9b%:,=\\$*[]'\"\u00e9\u540d\udce9\ud83d"),
    st.characters(),
)
_TEXT = st.text(_CHARS, max_size=24)
_LINE = st.integers(min_value=1, max_value=100_000)
_OFFSET = st.integers(min_value=0, max_value=10_000_000)
_NUMBER = st.floats(allow_nan=False, allow_infinity=False)

_LOCATIONS = st.builds(
    Location,
    path=_TEXT,
    start_line=_LINE,
    end_line=_LINE,
    start_col=_OFFSET,
    end_col=_OFFSET,
    start_byte=_OFFSET,
    end_byte=_OFFSET,
)
_SEEDS = st.builds(
    Seed,
    path=_TEXT,
    start_line=_LINE,
    end_line=_LINE,
    before=_TEXT,
    after=_TEXT,
    pattern=_TEXT,
    replacement=_TEXT,
    pattern_id=_TEXT,
)
_BINDINGS = st.builds(
    Binding,
    hole=st.integers(min_value=1, max_value=99).map("${}".format),
    kind=_TEXT,
    seed=_TEXT,
    site=_TEXT,
    widened=st.booleans(),
)
_CANDIDATES = st.builds(
    Candidate,
    id=st.text("0123456789abcdef", min_size=12, max_size=12).map("SIB-{}".format),
    analysis=st.sampled_from(["pattern", "parity"]),
    location=_LOCATIONS,
    snippet=_TEXT,
    confidence=st.floats(min_value=0.0, max_value=1.0),
    message=_TEXT,
    seed=_SEEDS,
    bindings=st.lists(_BINDINGS, max_size=3).map(tuple),
    evidence=st.lists(_TEXT, max_size=3).map(tuple),
    features=st.dictionaries(_TEXT, _NUMBER, max_size=3),
    patch=st.none() | _TEXT,
)
_REPORTS = st.builds(
    Report,
    candidates=st.lists(_CANDIDATES, max_size=3).map(tuple),
    skipped=st.lists(st.builds(Skipped, path=_TEXT, reason=_TEXT, detail=_TEXT), max_size=2).map(
        tuple
    ),
    stats=st.dictionaries(_TEXT, _NUMBER, max_size=3),
    tool_version=_TEXT,
)


# -- a validator for the JSON Schema subset the report schema uses -------------

_ANNOTATIONS = frozenset({"$schema", "$id", "$defs", "title", "description"})
_ASSERTIONS = frozenset(
    {
        "$ref",
        "type",
        "enum",
        "minimum",
        "maximum",
        "pattern",
        "properties",
        "required",
        "additionalProperties",
        "items",
    }
)
_TYPES: dict[str, Callable[[object], bool]] = {
    "null": lambda v: v is None,
    "boolean": lambda v: isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "number": lambda v: isinstance(v, int | float) and not isinstance(v, bool),
    "integer": lambda v: (
        (isinstance(v, int) and not isinstance(v, bool))
        or (isinstance(v, float) and v.is_integer())
    ),
}


def schema_errors(value: Any, schema: dict[str, Any], at: str = "$") -> list[str]:
    """Validate ``value`` against ``schema``; return one message per violation.

    Implements the keywords in ``_ASSERTIONS`` with their draft 2020-12
    meaning, and resolves ``$ref`` against the report schema.  A keyword outside
    that set fails the test instead of being skipped: a constraint the
    validator ignored would make the schema look tested when it is not.
    """
    unknown = set(schema) - _ANNOTATIONS - _ASSERTIONS
    assert not unknown, f"{at}: the test validator does not implement {sorted(unknown)}"
    errors: list[str] = []
    if "$ref" in schema:
        pointer: str = schema["$ref"]
        assert pointer.startswith("#/"), pointer
        target: Any = SCHEMA
        for key in pointer[2:].split("/"):
            target = target[key]
        errors += schema_errors(value, target, at)
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[name](value) for name in names):
            return [*errors, f"{at}: expected {' or '.join(names)}, got {value!r}"]
    if "enum" in schema and not any(type(value) is type(e) and value == e for e in schema["enum"]):
        errors.append(f"{at}: {value!r} is not one of {schema['enum']}")
    if _TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{at}: {value!r} is below the minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{at}: {value!r} is above the maximum {schema['maximum']}")
    if isinstance(value, str) and "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{at}: {value!r} does not match {schema['pattern']}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors += schema_errors(item, schema["items"], f"{at}[{index}]")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        errors += [
            f"{at}: missing {name!r}" for name in schema.get("required", []) if name not in value
        ]
        additional = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in properties:
                errors += schema_errors(item, properties[name], f"{at}.{name}")
            elif additional is False:
                errors.append(f"{at}: unexpected {name!r}")
            elif isinstance(additional, dict):
                errors += schema_errors(item, additional, f"{at}.{name}")
    return errors


def object_schemas(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Every subschema of ``schema`` that declares named properties."""
    found = [schema] if "properties" in schema else []
    for key in ("properties", "$defs"):
        for sub in schema.get(key, {}).values():
            found += object_schemas(sub)
    if isinstance(schema.get("items"), dict):
        found += object_schemas(schema["items"])
    return found


# -- render --------------------------------------------------------------------


def test_formats_are_the_documented_ones() -> None:
    assert FORMATS == ("text", "json", "sarif", "github")


def test_render_dispatches_on_the_format_name() -> None:
    assert render(REPORT, "text") == render_text(REPORT)
    assert render(REPORT, "text", color=True, show_patches=False) == render_text(
        REPORT, color=True, show_patches=False
    )
    assert render(REPORT, "json", color=True) == render_json(REPORT)
    assert render(REPORT, "sarif", color=True) == render_sarif(REPORT)
    assert render(REPORT, "github", color=True) == render_github(REPORT)


@pytest.mark.parametrize("fmt", ["", "TEXT", "yaml", "text "])
def test_render_rejects_unknown_formats(fmt: str) -> None:
    with pytest.raises(ValueError, match="unknown format"):
        render(REPORT, fmt)


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("report", [REPORT, EMPTY], ids=["two-candidates", "empty"])
def test_every_format_ends_with_exactly_one_newline(report: Report, fmt: str) -> None:
    out = render(report, fmt)
    assert out.endswith("\n")
    assert not out.endswith("\n\n")


# -- text ----------------------------------------------------------------------


def test_text_layout() -> None:
    assert render_text(REPORT) == TEXT


def test_text_has_no_escape_sequences_by_default() -> None:
    assert "\x1b" not in render_text(REPORT)
    assert "\x1b" not in render_explain(PATTERN_CANDIDATE)


def test_text_color_styles_header_evidence_and_patch() -> None:
    lines = render_text(REPORT, color=True).splitlines()
    assert lines[0] == (
        "\x1b[1msrc/io/reader.py:42:5  SIB-3f9a1c0b77de  confidence 0.87  [pattern]\x1b[0m"
    )
    assert "    \x1b[2m- 2 of 2 holes bound, 0 to the same text as the seed\x1b[0m" in lines
    assert "    \x1b[1m--- a/src/io/reader.py\x1b[0m" in lines
    assert "    \x1b[36m@@ -41,3 +41,3 @@\x1b[0m" in lines
    assert "    \x1b[31m-    k = read(self.data, size)\x1b[0m" in lines
    assert "    \x1b[32m+    k = read(self.data, size, timeout=T)\x1b[0m" in lines
    assert "         use(self.data, k)" in lines  # context lines stay plain


def test_text_color_changes_nothing_but_the_styling() -> None:
    assert SGR.sub("", render_text(REPORT, color=True)) == TEXT
    assert SGR.sub("", render_explain(PATTERN_CANDIDATE, color=True)) == EXPLAIN


def test_patch_colors_follow_the_hunk_not_the_line_prefix() -> None:
    # A removed line that starts with "--" and an added one that starts with "++"
    # look like file headers; inside a hunk they are not.
    patch = "--- a/x.c\n+++ b/x.c\n@@ -1,2 +1,2 @@\n---depth;\n+++depth;\n keep();\n"
    lines = render_text(one(replace(PATTERN_CANDIDATE, patch=patch)), color=True).splitlines()
    assert "    \x1b[1m--- a/x.c\x1b[0m" in lines
    assert "    \x1b[1m+++ b/x.c\x1b[0m" in lines
    assert "    \x1b[31m---depth;\x1b[0m" in lines
    assert "    \x1b[32m+++depth;\x1b[0m" in lines


def test_text_can_omit_patches() -> None:
    out = render_text(REPORT, show_patches=False)
    assert "patch:" not in out
    assert "+++ b/src/io/reader.py" not in out
    assert "  seed: src/io/writer.py:17\n\nsrc/proto/codec.py:88:1" in out


def test_text_snippet_is_cut_after_six_lines() -> None:
    def shown(snippet: str) -> list[str]:
        lines = render_text(one(replace(PARITY_CANDIDATE, snippet=snippet))).splitlines()
        return lines[2 : lines.index("  because:")]

    six = "\n".join(f"line{i}" for i in range(6))
    assert shown(six) == [f"    line{i}" for i in range(6)]
    assert shown(six + "\n") == [f"    line{i}" for i in range(6)]
    assert shown(six + "\nline6") == [*(f"    line{i}" for i in range(6)), "    ..."]


def test_text_snippet_keeps_its_shape() -> None:
    def shown(snippet: str, start_col: int) -> list[str]:
        location = replace(PARITY_CANDIDATE.location, start_col=start_col)
        candidate = replace(PARITY_CANDIDATE, snippet=snippet, location=location)
        lines = render_text(one(candidate)).splitlines()
        return lines[2 : lines.index("  because:")]

    # The span starts at column 8; its other lines lose the same eight columns.
    assert shown("if ok:\n            go()\n        done()", 8) == [
        "    if ok:",
        "        go()",
        "    done()",
    ]
    # A span that starts in the middle of its line: the closing bracket is the
    # shallowest line, and it bounds the shift.
    assert shown("call(\n        arg,\n    )", 12) == ["    call(", "        arg,", "    )"]
    # Tabs count as one column each, as in the model.
    assert shown("if ok {\n\t\tgo()\n\t}", 1) == ["    if ok {", "    \tgo()", "    }"]
    # Blank lines stay empty and CRLF line ends are dropped.
    assert shown("a = 1\r\n\r\nb = 2\r\n", 0) == ["    a = 1", "", "    b = 2"]


def test_text_clips_very_long_snippet_lines() -> None:
    out = render_text(one(replace(PARITY_CANDIDATE, snippet="x" * 5000)))
    line = out.splitlines()[2]
    assert line == "    " + "x" * 197 + "..."


def test_text_bindings_are_squeezed_onto_one_line() -> None:
    bindings = (
        Binding("$1", "call", "f(a)", "g(\n    first,\n    second,\n)", widened=True),
        Binding("$2", "string", '"k"', '"' + "v" * 100 + '"'),
    )
    out = render_text(one(replace(PATTERN_CANDIDATE, bindings=bindings)))
    expected = '  bindings: $1: f(a) -> g( first, second, )*, $2: "k" -> "' + "v" * 36 + "...\n"
    assert expected in out


def test_text_evidence_items_may_span_lines() -> None:
    out = render_text(one(replace(PARITY_CANDIDATE, evidence=("first\nsecond", "third"))))
    assert "  because:\n    - first\n      second\n    - third\n" in out


@pytest.mark.parametrize(
    ("report", "summary"),
    [
        (EMPTY, "no sibling candidates"),
        (replace(EMPTY, skipped=REPORT.skipped), "no sibling candidates; 1 edit skipped"),
        (replace(EMPTY, skipped=REPORT.skipped * 2), "no sibling candidates; 2 edits skipped"),
        (one(PATTERN_CANDIDATE), "1 candidate (1 pattern)"),
        (one(PARITY_CANDIDATE), "1 candidate (1 parity)"),
        (
            Report(candidates=(PARITY_CANDIDATE, PATTERN_CANDIDATE, PATTERN_CANDIDATE)),
            "3 candidates (2 pattern, 1 parity)",
        ),
        (REPORT, "2 candidates (1 pattern, 1 parity); 1 edit skipped"),
    ],
)
def test_summary_line(report: Report, summary: str) -> None:
    assert render_text(report).splitlines()[-1] == summary
    assert render_github(report).splitlines()[-1] == summary


def test_text_neutralizes_control_characters() -> None:
    location = replace(PATTERN_CANDIDATE.location, path="src/a\nb\x1b[2J.py", start_col=0)
    candidate = replace(
        PATTERN_CANDIDATE,
        location=location,
        message="clear\x1b[2Jscreen\x07",
        snippet="x = 1\x1b]0;title\x07\n\ty = '\x9b31m'",
        evidence=("back\x08space",),
        patch="+\x1b[31mnot red\r\n",
    )
    out = render_text(one(candidate))
    assert not CONTROL.search(out)
    assert out.startswith("src/a\\nb\\x1b[2J.py:42:1  SIB-3f9a1c0b77de")
    assert "  clear\\x1b[2Jscreen\\x07\n" in out
    assert "    x = 1\\x1b]0;title\\x07\n    \ty = '\\x9b31m'\n" in out
    assert "    - back\\x08space\n" in out
    assert "    +\\x1b[31mnot red\n" in out
    assert not CONTROL.search(render_explain(candidate))


def test_text_shows_undecodable_path_bytes_as_escapes() -> None:
    # A file name that is not UTF-8 reaches Python as lone surrogates, which a
    # UTF-8 terminal stream cannot encode.
    location = replace(PATTERN_CANDIDATE.location, path="caf\udce9.py")
    out = render_text(one(replace(PATTERN_CANDIDATE, location=location)))
    assert out.startswith("caf\\udce9.py:42:5")
    out.encode("utf-8")


@settings(max_examples=60, deadline=None)
@given(_REPORTS)
def test_terminal_output_is_inert_for_any_report(report: Report) -> None:
    plain = render_text(report)
    assert not CONTROL.search(plain)
    assert plain.endswith("\n")
    assert not plain.endswith("\n\n")
    assert SGR.sub("", render_text(report, color=True)) == plain
    for candidate in report.candidates:
        explained = render_explain(candidate)
        assert not CONTROL.search(explained)
        assert SGR.sub("", render_explain(candidate, color=True)) == explained


# -- explain -------------------------------------------------------------------


def test_explain_layout() -> None:
    assert render_explain(PATTERN_CANDIDATE) == EXPLAIN


def test_explain_color_styles_headings_evidence_and_patch() -> None:
    lines = render_explain(PATTERN_CANDIDATE, color=True).splitlines()
    assert lines[0] == "\x1b[1mid:\x1b[0m          SIB-3f9a1c0b77de"
    assert "\x1b[1mbindings:\x1b[0m" in lines
    assert "  \x1b[2m- 2 of 2 holes bound, 0 to the same text as the seed\x1b[0m" in lines
    assert "    \x1b[32m+    k = read(self.data, size, timeout=T)\x1b[0m" in lines


def test_explain_says_what_a_candidate_lacks() -> None:
    out = render_explain(replace(PARITY_CANDIDATE, features={}, evidence=()))
    assert "\nfeatures: (none)\n" in out
    assert "\nbindings: (none)\n" in out
    assert "\nevidence: (none)\n" in out
    assert out.endswith("\npatch: (none)\n")
    # The whole snippet is shown, not the six-line excerpt of the listing.
    assert "        case Kind.K7: return 7\n" in out
    assert "..." not in out
    assert "\nseed edit: src/proto/kinds.py:5\n  before:\n    {K0, K1, K2}\n" in out


def test_explain_marks_empty_seed_sides() -> None:
    seed = replace(PATTERN_SEED, before="", pattern="", pattern_id="")
    out = render_explain(replace(PATTERN_CANDIDATE, seed=seed))
    assert "  before:\n    (empty)\n  after:\n    n = read(buf, size, timeout=T)\n" in out
    assert "\npattern:\n    (empty)\n" in out


def test_explain_table_aligns_wide_characters() -> None:
    # Two CJK characters occupy four terminal cells, like "name".
    bindings = (
        Binding("$1", "string", "name", "x"),
        Binding("$2", "string", "\u540d\u524d", "y"),
    )
    out = render_explain(replace(PATTERN_CANDIDATE, bindings=bindings))
    assert (
        "bindings:\n"
        "  hole  kind    seed  site  widened\n"
        "  $1    string  name  x     no\n"
        "  $2    string  \u540d\u524d  y     no\n"
    ) in out


def test_explain_keeps_multi_line_messages_in_their_column() -> None:
    out = render_explain(replace(PATTERN_CANDIDATE, message="first\nsecond"))
    assert "message:     first\n             second\n" in out


# -- json ----------------------------------------------------------------------


def test_json_round_trips() -> None:
    out = render_json(REPORT)
    assert json.loads(out) == REPORT.to_json()
    assert out == json.dumps(REPORT.to_json(), indent=2, ensure_ascii=False) + "\n"
    assert out.startswith('{\n  "schema_version": "1.0",\n  "tool": {\n    "name": "siblint",')


def test_json_keeps_non_ascii_text() -> None:
    candidate = replace(PATTERN_CANDIDATE, message="na\u00efve caf\u00e9 \u540d\u524d")
    assert '"message": "na\u00efve caf\u00e9 \u540d\u524d"' in render_json(one(candidate))


def test_json_writes_lone_surrogates_as_escapes() -> None:
    """A byte that is not UTF-8 reaches the report as a lone surrogate; UTF-8 cannot hold one."""
    location = replace(PATTERN_CANDIDATE.location, path="caf\udce9.py")
    report = one(replace(PATTERN_CANDIDATE, location=location, message="half \ud83d pair"))
    out = render_json(report)
    assert '"path": "caf\\udce9.py"' in out
    assert '"message": "half \\ud83d pair"' in out
    assert out.encode("utf-8").decode("utf-8") == out
    assert json.loads(out) == report.to_json()


@settings(max_examples=100, deadline=None)
@given(_REPORTS, st.sampled_from(FORMATS))
def test_every_format_is_utf8_text_for_any_report(report: Report, fmt: str) -> None:
    out = render(report, fmt)
    assert out.encode("utf-8").decode("utf-8") == out


@settings(max_examples=60, deadline=None)
@given(_REPORTS)
def test_json_round_trips_for_any_report(report: Report) -> None:
    assert json.loads(render_json(report)) == report.to_json()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_json_formats_refuse_non_finite_numbers(value: float) -> None:
    report = one(replace(PATTERN_CANDIDATE, features={"bad": value}))
    with pytest.raises(ValueError, match="not JSON compliant"):
        render_json(report)
    with pytest.raises(ValueError, match="not JSON compliant"):
        render_sarif(one(replace(PATTERN_CANDIDATE, confidence=value)))


def test_json_matches_the_schema() -> None:
    assert schema_errors(json.loads(render_json(REPORT)), SCHEMA) == []
    assert schema_errors(json.loads(render_json(EMPTY)), SCHEMA) == []


@settings(max_examples=60, deadline=None)
@given(_REPORTS)
def test_json_matches_the_schema_for_any_report(report: Report) -> None:
    document = json.loads(render_json(report))
    assert document == report.to_json()
    assert schema_errors(document, SCHEMA) == []


def _set(path: list[str | int], value: object) -> Callable[[Any], None]:
    def mutate(document: Any) -> None:
        for key in path[:-1]:
            document = document[key]
        document[path[-1]] = value

    return mutate


def _delete(path: list[str | int]) -> Callable[[Any], None]:
    def mutate(document: Any) -> None:
        for key in path[:-1]:
            document = document[key]
        del document[path[-1]]

    return mutate


FIRST: list[str | int] = ["candidates", 0]


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (_delete(["schema_version"]), "$: missing 'schema_version'"),
        (_set(["schema_version"], "2.0"), "$.schema_version: '2.0' is not one of ['1.0']"),
        (_set(["schema_version"], 1.0), "$.schema_version: expected string, got 1.0"),
        (_set(["generator"], "x"), "$: unexpected 'generator'"),
        (_set(["tool", "name"], "other"), "$.tool.name: 'other' is not one of ['siblint']"),
        (_set(["candidates"], {}), "$.candidates: expected array, got {}"),
        (_set(["stats", "files"], "many"), "$.stats.files: expected number, got 'many'"),
        (_delete([*FIRST, "patch"]), "$.candidates[0]: missing 'patch'"),
        (_set([*FIRST, "patch"], 3), "$.candidates[0].patch: expected string or null, got 3"),
        (_set([*FIRST, "rank"], 1), "$.candidates[0]: unexpected 'rank'"),
        (
            _set([*FIRST, "id"], "SIB-3F9A1C0B77DE"),
            "$.candidates[0].id: 'SIB-3F9A1C0B77DE' does not match ^SIB-[0-9a-f]{12}$",
        ),
        (
            _set([*FIRST, "analysis"], "taint"),
            "$.candidates[0].analysis: 'taint' is not one of ['pattern', 'parity']",
        ),
        (
            _set([*FIRST, "confidence"], 1.5),
            "$.candidates[0].confidence: 1.5 is above the maximum 1",
        ),
        (
            _set([*FIRST, "confidence"], -0.1),
            "$.candidates[0].confidence: -0.1 is below the minimum 0",
        ),
        (
            _set([*FIRST, "location", "start_line"], 0),
            "$.candidates[0].location.start_line: 0 is below the minimum 1",
        ),
        (
            _set([*FIRST, "location", "start_line"], True),
            "$.candidates[0].location.start_line: expected integer, got True",
        ),
        (
            _set([*FIRST, "location", "start_col"], 4.5),
            "$.candidates[0].location.start_col: expected integer, got 4.5",
        ),
        (
            _set([*FIRST, "location", "end_byte"], -1),
            "$.candidates[0].location.end_byte: -1 is below the minimum 0",
        ),
        (_delete([*FIRST, "seed", "pattern_id"]), "$.candidates[0].seed: missing 'pattern_id'"),
        (
            _set([*FIRST, "bindings", 0, "hole"], "x"),
            "$.candidates[0].bindings[0].hole: 'x' does not match ^\\$[1-9][0-9]*$",
        ),
        (
            _set([*FIRST, "bindings", 1, "widened"], 0),
            "$.candidates[0].bindings[1].widened: expected boolean, got 0",
        ),
        (
            _set([*FIRST, "evidence", 0], None),
            "$.candidates[0].evidence[0]: expected string, got None",
        ),
        (
            _set([*FIRST, "features", "ring_sim"], "high"),
            "$.candidates[0].features.ring_sim: expected number, got 'high'",
        ),
        (_set(["skipped", 0, "detail"], None), "$.skipped[0].detail: expected string, got None"),
    ],
)
def test_schema_rejects_documents_that_break_it(mutate: Callable[[Any], None], error: str) -> None:
    document = json.loads(render_json(REPORT))
    mutate(document)
    assert schema_errors(document, SCHEMA) == [error]


def test_schema_declares_every_field_as_required_and_nothing_else() -> None:
    # The model always writes every field, so the schema can be closed: adding a
    # field to the model without versioning it fails ``test_json_matches_the_schema``.
    assert SCHEMA["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert SCHEMA["$id"].endswith(f"/docs/schema/{SCHEMA_PATH.name}")
    assert SCHEMA["properties"]["schema_version"]["enum"] == [SCHEMA_VERSION]
    schemas = object_schemas(SCHEMA)
    assert len(schemas) == 7  # document, tool, candidate, location, seed, binding, skipped
    for schema in schemas:
        assert schema["additionalProperties"] is False
        assert sorted(schema["required"]) == sorted(schema["properties"])


# -- docs/SCHEMA.md ------------------------------------------------------------

ID_INGREDIENTS = (
    "SHA-256",
    "12 hexadecimal digits",
    "the analysis name",
    "`seed.pattern_id`",
    "the path of the file",
    "`snippet` with every run of whitespace collapsed",
    "the ordinal of the site",
    "Line numbers are not part of it",
)


def test_schema_doc_names_every_field() -> None:
    names = {name for schema in object_schemas(SCHEMA) for name in schema["properties"]}
    assert len(names) == 36
    missing = sorted(name for name in names if f"`{name}`" not in SCHEMA_DOC)
    assert missing == []


def test_schema_doc_states_every_ingredient_of_the_id() -> None:
    section = SCHEMA_DOC.split("### Stable ids", 1)[1].split("\n## ", 1)[0]
    missing = [text for text in ID_INGREDIENTS if text not in section]
    assert missing == []


def test_schema_doc_example_is_a_valid_document() -> None:
    blocks = re.findall(r"```json\n(.*?)```", SCHEMA_DOC, flags=re.DOTALL)
    assert len(blocks) == 1
    example = json.loads(blocks[0])
    assert schema_errors(example, SCHEMA) == []
    assert example["schema_version"] == SCHEMA_VERSION
    # Written exactly as the tool writes it.
    assert blocks[0] == json.dumps(example, indent=2, ensure_ascii=False) + "\n"


def test_schema_doc_states_the_exit_codes() -> None:
    table = SCHEMA_DOC.split("## Exit codes")[1].split("##")[0]
    assert re.findall(r"^\| (\d) \|", table, flags=re.MULTILINE) == ["0", "1", "2"]


# -- sarif ---------------------------------------------------------------------


def path_bytes(path: str) -> bytes:
    """The bytes of a file name: escaped bytes restored, any other lone surrogate as is."""
    return b"".join(
        ch.encode("utf-8", "surrogateescape" if "\udc80" <= ch <= "\udcff" else "surrogatepass")
        for ch in path
    )


def sarif(report: Report) -> dict[str, Any]:
    out = render_sarif(report)
    log: dict[str, Any] = json.loads(out)
    canonical = json.dumps(log, indent=2, ensure_ascii=False) + "\n"
    assert out == re.sub(r"[\ud800-\udfff]", lambda m: f"\\u{ord(m[0]):04x}", canonical)
    return log


def test_sarif_log_structure() -> None:
    log = sarif(REPORT)
    assert list(log) == ["$schema", "version", "runs"]
    assert log["$schema"] == "https://json.schemastore.org/sarif-2.1.0.json"
    assert log["version"] == "2.1.0"
    assert len(log["runs"]) == 1
    run = log["runs"][0]
    assert sorted(run) == ["results", "tool"]  # in particular, no originalUriBaseIds

    driver = run["tool"]["driver"]
    assert driver["name"] == "siblint"
    assert driver["version"] == "0.1.0"
    assert driver["informationUri"] == "https://github.com/raj200501/siblint"
    assert [rule["id"] for rule in driver["rules"]] == ["sibling-site", "enum-parity"]
    for rule in driver["rules"]:
        assert sorted(rule) == [
            "defaultConfiguration",
            "fullDescription",
            "helpUri",
            "id",
            "shortDescription",
        ]
        assert rule["defaultConfiguration"] == {"level": "warning"}
        assert rule["shortDescription"]["text"].endswith(".")
        assert len(rule["fullDescription"]["text"]) > len(rule["shortDescription"]["text"])
        assert rule["helpUri"].startswith("https://github.com/raj200501/siblint/")


def test_sarif_results() -> None:
    first, second = sarif(REPORT)["runs"][0]["results"]
    assert first == {
        "ruleId": "sibling-site",
        "ruleIndex": 0,
        "level": "warning",
        "message": {"text": PATTERN_CANDIDATE.message},
        "locations": [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": "src/io/reader.py", "uriBaseId": "%SRCROOT%"},
                    # 0-based columns 4 and 21 of the model; SARIF counts from 1.
                    "region": {"startLine": 42, "startColumn": 5, "endLine": 43, "endColumn": 22},
                }
            }
        ],
        "partialFingerprints": {"siblint/v1": "SIB-3f9a1c0b77de"},
        "relatedLocations": [
            {
                "id": 0,
                "message": {"text": "seed edit"},
                "physicalLocation": {
                    "artifactLocation": {"uri": "src/io/writer.py", "uriBaseId": "%SRCROOT%"},
                    "region": {"startLine": 17, "endLine": 18},
                },
            }
        ],
        "properties": {
            "confidence": 0.8749,
            "analysis": "pattern",
            "patternId": "a1b2c3d4e5f6",
            "bindings": [
                {
                    "hole": "$1",
                    "kind": "identifier",
                    "seed": "buf",
                    "site": "self.data",
                    "widened": True,
                },
                {"hole": "$2", "kind": "identifier", "seed": "n", "site": "k", "widened": False},
            ],
            "evidence": list(PATTERN_CANDIDATE.evidence),
            "patch": PATCH,
        },
    }
    assert second["ruleId"] == "enum-parity"
    assert second["ruleIndex"] == 1
    assert second["level"] == "note"
    assert second["locations"][0]["physicalLocation"]["region"] == {
        "startLine": 88,
        "startColumn": 1,
        "endLine": 96,
        "endColumn": 28,
    }
    assert second["properties"] == {
        "confidence": 0.41,
        "analysis": "parity",
        "patternId": "ffee00112233",
        "bindings": [],
        "evidence": ["shares 3 of 3 keys with the changed enum"],
    }


@pytest.mark.parametrize(
    ("confidence", "level", "command"),
    [
        (1.0, "warning", "warning"),
        (0.5, "warning", "warning"),
        # Levels follow the confidence as reported, which is rounded to four places.
        (0.49996, "warning", "warning"),
        (0.49994, "note", "notice"),
        (0.0, "note", "notice"),
    ],
)
def test_level_follows_the_reported_confidence(confidence: float, level: str, command: str) -> None:
    report = one(replace(PATTERN_CANDIDATE, confidence=confidence))
    result = sarif(report)["runs"][0]["results"][0]
    assert result["level"] == level
    assert (result["properties"]["confidence"] >= 0.5) == (level == "warning")
    assert render_github(report).startswith(f"::{command} file=")


def test_sarif_paths_are_uri_references() -> None:
    def uri(path: str) -> str:
        location = replace(PATTERN_CANDIDATE.location, path=path)
        result = sarif(one(replace(PATTERN_CANDIDATE, location=location)))["runs"][0]["results"][0]
        found: str = result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        return found

    assert uri("src/pkg/mod_a-b.c~1.py") == "src/pkg/mod_a-b.c~1.py"
    assert uri("docs/my file#1,v2?.py") == "docs/my%20file%231%2Cv2%3F.py"
    assert uri("c:x/100%.py") == "c%3Ax/100%25.py"
    assert uri("src/\u540d\u524d.py") == "src/%E5%90%8D%E5%89%8D.py"
    assert unquote(uri("src/\u540d\u524d.py")) == "src/\u540d\u524d.py"
    # The byte a non-UTF-8 file name really has, not a replacement character.
    assert uri("caf\udce9.py") == "caf%E9.py"
    # A lone surrogate that stands for no byte (a Windows file name can hold one).
    assert uri("\udd00.py") == "%ED%B4%80.py"
    assert uri("caf\udce9/\ud83d.py") == "caf%E9/%ED%A0%BD.py"


def test_sarif_region_of_a_span_that_ends_with_its_newline() -> None:
    def region(start_col: int, end_col: int, start_byte: int, end_byte: int) -> dict[str, int]:
        location = Location("src/x.py", 7, 7, start_col, end_col, start_byte, end_byte)
        result = sarif(one(replace(PATTERN_CANDIDATE, location=location)))["runs"][0]["results"][0]
        found: dict[str, int] = result["locations"][0]["physicalLocation"]["region"]
        return found

    # "x = 1\n" after four columns of indentation on line 7: the end is column 0
    # of line 8, which the model reports with end_line 7.  An end column of 1
    # would lie before the start.
    assert region(start_col=4, end_col=0, start_byte=90, end_byte=96) == {
        "startLine": 7,
        "startColumn": 5,
        "endLine": 7,
    }
    # An empty span at the start of a line is an insertion point and keeps its end.
    assert region(start_col=0, end_col=0, start_byte=86, end_byte=86) == {
        "startLine": 7,
        "startColumn": 1,
        "endLine": 7,
        "endColumn": 1,
    }


def test_sarif_help_links_point_at_sections_of_the_schema_doc() -> None:
    headings = {
        re.sub(r"[^a-z0-9 -]", "", heading.lower()).replace(" ", "-")
        for heading in re.findall(r"^#+ (.+)$", SCHEMA_DOC, flags=re.MULTILINE)
    }
    for rule in sarif(EMPTY)["runs"][0]["tool"]["driver"]["rules"]:
        page, _, anchor = rule["helpUri"].partition("#")
        assert page == "https://github.com/raj200501/siblint/blob/main/docs/SCHEMA.md"
        assert anchor in headings


@settings(max_examples=60, deadline=None)
@given(_REPORTS)
def test_sarif_is_consistent_for_any_report(report: Report) -> None:
    results = sarif(report)["runs"][0]["results"]
    assert len(results) == len(report.candidates)
    for candidate, result in zip(report.candidates, results, strict=True):
        physical = result["locations"][0]["physicalLocation"]
        related = result["relatedLocations"][0]["physicalLocation"]
        for uri, path in (
            (physical["artifactLocation"]["uri"], candidate.location.path),
            (related["artifactLocation"]["uri"], candidate.seed.path),
        ):
            assert unquote_to_bytes(uri) == path_bytes(path)
            assert re.fullmatch(r"[A-Za-z0-9_.~/%-]*", uri)
        assert all(value >= 1 for value in physical["region"].values())
        assert result["partialFingerprints"] == {"siblint/v1": candidate.id}
        assert result["ruleId"] == ("sibling-site", "enum-parity")[result["ruleIndex"]]
        assert result["message"] == {"text": candidate.message}
        assert ("patch" in result["properties"]) == (candidate.patch is not None)
        assert result["properties"]["bindings"] == [b.to_json() for b in candidate.bindings]


# -- github --------------------------------------------------------------------


def test_github_commands_never_carry_a_lone_surrogate() -> None:
    """The runner reads UTF-8.  A byte of a file name that is not UTF-8 becomes U+FFFD,
    which is how the web interface shows such a name; in the message it stays visible."""
    location = replace(PATTERN_CANDIDATE.location, path="caf\udce9.py")
    candidate = replace(PATTERN_CANDIDATE, location=location, message="half \ud83d pair")
    out = render_github(one(candidate))
    assert "file=caf\ufffd.py," in out
    assert "::half \\ud83d pair%0A" in out
    assert out.encode("utf-8").decode("utf-8") == out


LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def escaped(text: str) -> str:
    """``text`` with every lone surrogate spelled out, as the text and github formats show it."""
    return LONE_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", text)


def parse_command(line: str) -> tuple[str, dict[str, str], str]:
    """Split a workflow command the way the Actions runner does."""
    assert line.startswith("::"), line
    end = line.index("::", 2)
    name, _, attributes = line[2:end].partition(" ")
    properties: dict[str, str] = {}
    for attribute in attributes.split(","):
        key, _, value = attribute.partition("=")
        for escaped, char in (
            ("%0D", "\r"),
            ("%0A", "\n"),
            ("%3A", ":"),
            ("%2C", ","),
            ("%25", "%"),
        ):
            value = value.replace(escaped, char)
        properties[key] = value
    data = line[end + 2 :]
    for escaped, char in (("%0D", "\r"), ("%0A", "\n"), ("%25", "%")):
        data = data.replace(escaped, char)
    return name, properties, data


def test_github_commands() -> None:
    assert render_github(REPORT) == (
        "::warning file=src/io/reader.py,line=42,endLine=43,col=5,"
        "title=siblint SIB-3f9a1c0b77de (confidence 0.87)::"
        "possible missed sibling: same shape as code this diff rewrote at src/io/writer.py:17"
        "%0Acontains the 2 syntax node(s) the edit rewrote or deleted"
        "%0Aseed: src/io/writer.py:17\n"
        "::notice file=src/proto/codec.py,line=88,endLine=96,col=1,"
        "title=siblint SIB-0c4d5e6f7a8b (confidence 0.41)::"
        "enumeration parity: this match lacks key Kind.TRACE"
        "%0Ashares 3 of 3 keys with the changed enum"
        "%0Aseed: src/proto/kinds.py:5\n"
        "2 candidates (1 pattern, 1 parity); 1 edit skipped\n"
    )


def test_github_escapes_like_the_actions_toolkit() -> None:
    candidate = replace(
        PATTERN_CANDIDATE,
        location=Location("src/a,b:c%d.py", 3, 3, 4, 9, 40, 45),
        confidence=0.9,
        message="first line\r\n100% sure: yes, really",
        evidence=("why: because,\nreally", "not shown"),
        seed=replace(PATTERN_SEED, path="lib/x,y.py", start_line=7),
    )
    out = render_github(one(candidate))
    command = out.splitlines()[0]
    assert out.count("\n") == 2
    assert "\r" not in out
    # Property values escape "%", line breaks, ":" and ","; the message only the
    # first two, so its commas and colons stay readable.
    assert command == (
        "::warning file=src/a%2Cb%3Ac%25d.py,line=3,endLine=3,col=5,"
        "title=siblint SIB-3f9a1c0b77de (confidence 0.90)::"
        "first line%0D%0A100%25 sure: yes, really"
        "%0Awhy: because,%0Areally"
        "%0Aseed: lib/x,y.py:7"
    )
    assert parse_command(command) == (
        "warning",
        {
            "file": "src/a,b:c%d.py",
            "line": "3",
            "endLine": "3",
            "col": "5",
            "title": "siblint SIB-3f9a1c0b77de (confidence 0.90)",
        },
        "first line\r\n100% sure: yes, really\nwhy: because,\nreally\nseed: lib/x,y.py:7",
    )


def test_github_message_without_evidence() -> None:
    out = render_github(one(replace(PARITY_CANDIDATE, evidence=())))
    assert out.splitlines()[0].endswith(
        "::enumeration parity: this match lacks key Kind.TRACE%0Aseed: src/proto/kinds.py:5"
    )


@settings(max_examples=60, deadline=None)
@given(_REPORTS)
def test_github_commands_survive_the_runner_for_any_report(report: Report) -> None:
    out = render_github(report)
    assert "\r" not in out
    lines = out.split("\n")
    # One line per candidate, the summary, and the empty string after the last newline:
    # nothing in a report can start a line of its own.
    assert len(lines) == len(report.candidates) + 2
    assert not lines[-2].startswith("::")
    for candidate, line in zip(report.candidates, lines, strict=False):
        name, properties, message = parse_command(line)
        assert name in ("warning", "notice")
        assert list(properties) == ["file", "line", "endLine", "col", "title"]
        assert properties["file"] == LONE_SURROGATE.sub("\ufffd", candidate.location.path)
        assert properties["line"] == str(candidate.location.start_line)
        assert properties["endLine"] == str(candidate.location.end_line)
        assert properties["col"] == str(candidate.location.start_col + 1)
        assert candidate.id in properties["title"]
        assert message.startswith(escaped(candidate.message.strip()))
        assert message.endswith(escaped(f"seed: {candidate.seed.path}:{candidate.seed.start_line}"))


# -- empty report --------------------------------------------------------------


def test_empty_report_in_every_format() -> None:
    assert render_text(EMPTY) == "no sibling candidates\n"
    assert render_text(EMPTY, color=True) == "no sibling candidates\n"
    assert render_github(EMPTY) == "no sibling candidates\n"
    assert json.loads(render_json(EMPTY)) == {
        "schema_version": "1.0",
        "tool": {"name": "siblint", "version": ""},
        "candidates": [],
        "skipped": [],
        "stats": {},
    }
    run = sarif(EMPTY)["runs"][0]
    assert run["results"] == []
    assert len(run["tool"]["driver"]["rules"]) == 2
