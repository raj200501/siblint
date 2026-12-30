"""Rendering a :class:`~siblint.model.Report` for people and for machines.

Four formats share the one data model:

``text``
    For a terminal.  One block per candidate in rank order, then a summary line.

``json``
    The documented, versioned document (``docs/SCHEMA.md``); exactly
    :meth:`Report.to_json <siblint.model.Report.to_json>`, pretty-printed.

``sarif``
    A SARIF 2.1.0 log for code-scanning uploads.

``github``
    GitHub Actions workflow commands, which the runner turns into annotations.

Every renderer is a pure function of its arguments and returns a string that
ends in exactly one newline.  Nothing here reads the repository, the
environment or the clock, so the same report always renders to the same bytes.

The text a report carries (paths, snippets, messages, patches) comes from the
checked repository and is treated as untrusted:

* the terminal formats show control characters as visible escapes, so a file
  cannot move the cursor, recolour the screen or hide a finding, and the only
  escape sequences in the output are the ones ``color=True`` asks for;
* the ``github`` format escapes line breaks in everything it interpolates, so
  repository text cannot start a workflow command of its own;
* the JSON formats refuse non-finite numbers instead of writing the ``NaN`` and
  ``Infinity`` tokens that strict parsers reject.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import quote

from siblint.model import ANALYSIS_PARITY, ANALYSIS_PATTERN, Binding, Candidate, Location, Report

__all__ = [
    "FORMATS",
    "render",
    "render_explain",
    "render_github",
    "render_json",
    "render_sarif",
    "render_text",
]

#: Names accepted by :func:`render`, in the order the command line lists them.
FORMATS = ("text", "json", "sarif", "github")

_SARIF_SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
_SARIF_VERSION = "2.1.0"
_INFORMATION_URI = "https://github.com/raj200501/siblint"
_HELP_URI = f"{_INFORMATION_URI}/blob/main/docs/SCHEMA.md"
_SRCROOT = "%SRCROOT%"
# Key of the stable candidate id in SARIF ``partialFingerprints``.  The suffix
# versions the id algorithm, not the tool: it changes only if ids are computed
# differently, which would otherwise make every tracked result look new.
_FINGERPRINT_KEY = "siblint/v1"

# Rule metadata for SARIF, indexed by ``ruleIndex``.
_RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "sibling-site",
        "shortDescription": {"text": "Sibling site that the diff left unchanged."},
        "fullDescription": {
            "text": (
                "This code matches the structural pattern generalized from an edit in the "
                "diff, but the diff does not touch it. The same edit may be needed here."
            )
        },
        "helpUri": f"{_HELP_URI}#pattern-analysis",
        "defaultConfiguration": {"level": "warning"},
    },
    {
        "id": "enum-parity",
        "shortDescription": {"text": "Enumeration site that was not updated with its siblings."},
        "fullDescription": {
            "text": (
                "The diff changes the set of members handled at one enumeration site, such as "
                "the arms of a match or switch or a list of key literals. This site "
                "enumerates the same members and was not changed to match."
            )
        },
        "helpUri": f"{_HELP_URI}#parity-analysis",
        "defaultConfiguration": {"level": "warning"},
    },
)
# An analysis this module does not know is filed under the general rule; its
# real name still travels in ``properties.analysis``.
_RULE_INDEX = {ANALYSIS_PATTERN: 0, ANALYSIS_PARITY: 1}

#: Candidates at or above this confidence are warnings; the rest are notes.
_WARNING_CONFIDENCE = 0.5

_SNIPPET_LINES = 6  # snippet lines shown per candidate in the text format
_LINE_WIDTH = 200  # longer snippet lines (minified code) are clipped
_BINDING_WIDTH = 40  # per side of one binding on the compact bindings line
_CELL_WIDTH = 60  # per cell of the bindings table in ``render_explain``

# SGR parameters.  Every painted span is closed on its own line, so cutting the
# output anywhere (``| head``) cannot leave the terminal in a styled state.
_BOLD = "1"
_DIM = "2"
_RED = "31"
_GREEN = "32"
_CYAN = "36"

# C0 and C1 controls, DEL and lone surrogates.  Tabs are legitimate inside a
# source line and survive there; a single-line field keeps nothing.
_UNSAFE_IN_LINE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\ud800-\udfff]")
_UNSAFE_IN_FIELD = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")

_HUNK_HEADER = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def render(report: Report, fmt: str, *, color: bool = False, show_patches: bool = True) -> str:
    """Render ``report`` in the format named ``fmt`` (one of :data:`FORMATS`).

    ``color`` and ``show_patches`` only affect the ``text`` format: the machine
    formats are never styled and always carry the patch.  An unknown format
    raises :class:`ValueError`.
    """
    if fmt == "text":
        return render_text(report, color=color, show_patches=show_patches)
    if fmt == "json":
        return render_json(report)
    if fmt == "sarif":
        return render_sarif(report)
    if fmt == "github":
        return render_github(report)
    raise ValueError(f"unknown format {fmt!r}; expected one of: {', '.join(FORMATS)}")


# -- text ----------------------------------------------------------------------


def render_text(report: Report, *, color: bool = False, show_patches: bool = True) -> str:
    """Render ``report`` for a terminal.

    Candidates keep the order they have in the report, which is the ranking.
    Each block is a header line (``path:line:col  ID  confidence 0.87
    [analysis]``), the message, the first lines of the matched code, the
    evidence, the bindings (``hole: seed text -> site text``, with ``*`` after
    a widened binding), the seed reference and, if ``show_patches``, the
    proposed patch.  The last line summarizes the run.

    The listing is meant to be scanned, so it is bounded: snippets stop after
    six lines, very long lines are clipped and binding texts are squeezed onto
    one line.  ``render_explain`` and the JSON format show everything.
    """
    out: list[str] = []
    for candidate in report.candidates:
        out.extend(_candidate_block(candidate, color=color, show_patches=show_patches))
        out.append("")
    out.append(_summary(report))
    return "\n".join(out) + "\n"


def _candidate_block(candidate: Candidate, *, color: bool, show_patches: bool) -> list[str]:
    seed = candidate.seed
    out = [_paint(_header(candidate), _BOLD, color)]
    out += _indent(_block(candidate.message), 2)

    snippet = _snippet(candidate.snippet, candidate.location.start_col, width=_LINE_WIDTH)
    if len(snippet) > _SNIPPET_LINES:
        snippet = [*snippet[:_SNIPPET_LINES], "..."]
    out += _indent(snippet, 4)

    if candidate.evidence:
        out.append("  because:")
        out += _indent(_bullets(candidate.evidence, color), 4)
    if candidate.bindings:
        out.append(f"  bindings: {_bindings_line(candidate.bindings)}")
    out.append(f"  seed: {_field(seed.path)}:{seed.start_line}")
    if show_patches and candidate.patch is not None:
        out.append("  patch:")
        out += _indent(_patch(candidate.patch, color), 4)
    return out


def _header(candidate: Candidate) -> str:
    loc = candidate.location
    return (
        f"{_field(loc.path)}:{loc.start_line}:{loc.start_col + 1}"
        f"  {_field(candidate.id)}"
        f"  confidence {_confidence(candidate):.2f}"
        f"  [{_field(candidate.analysis)}]"
    )


def _summary(report: Report) -> str:
    """The closing line: ``3 candidates (2 pattern, 1 parity); 1 edit skipped``."""
    total = len(report.candidates)
    if total == 0:
        text = "no sibling candidates"
    else:
        counts = Counter(candidate.analysis for candidate in report.candidates)
        known = [name for name in (ANALYSIS_PATTERN, ANALYSIS_PARITY) if name in counts]
        other = sorted(name for name in counts if name not in known)
        breakdown = ", ".join(f"{counts[name]} {_field(name)}" for name in known + other)
        text = f"{total} candidate{'' if total == 1 else 's'} ({breakdown})"
    skipped = len(report.skipped)
    if skipped:
        text += f"; {skipped} edit{'' if skipped == 1 else 's'} skipped"
    return text


def _bindings_line(bindings: Sequence[Binding]) -> str:
    return ", ".join(
        f"{_field(b.hole)}: {_inline(b.seed, _BINDING_WIDTH)} -> {_inline(b.site, _BINDING_WIDTH)}"
        f"{'*' if b.widened else ''}"
        for b in bindings
    )


def _bullets(items: Iterable[str], color: bool) -> list[str]:
    """One ``- `` bullet per item; lines after an item's first hang under its text."""
    out: list[str] = []
    for item in items:
        first, *rest = _block(item) or [""]
        out.append(_paint(f"- {first}".rstrip(), _DIM, color))
        out.extend(_paint(f"  {line}", _DIM, color) for line in rest)
    return out


def _patch(patch: str, color: bool) -> list[str]:
    """Display lines of a unified diff, coloured like ``git diff`` when ``color``.

    Inside a hunk the first character decides, and the line counts of the hunk
    header say where the hunk ends.  Without that, a removed line whose text
    starts with ``--`` (``--depth;``) would be taken for a file header.
    """
    lines = _block(patch)
    if not color:
        return lines
    out: list[str] = []
    old = new = 0  # lines the current hunk still owes on each side
    for line in lines:
        code = ""
        if line.startswith("\\"):  # "\ No newline at end of file" counts on neither side
            pass
        elif old > 0 or new > 0:
            if line.startswith("+"):
                new -= 1
                code = _GREEN
            elif line.startswith("-"):
                old -= 1
                code = _RED
            else:
                old -= 1
                new -= 1
        elif match := _HUNK_HEADER.match(line):
            old = 1 if match[1] is None else int(match[1])
            new = 1 if match[2] is None else int(match[2])
            code = _CYAN
        elif line.startswith(("--- ", "+++ ", "diff ", "index ")):
            code = _BOLD
        elif line.startswith("+"):
            code = _GREEN
        elif line.startswith("-"):
            code = _RED
        out.append(_paint(line, code, color))
    return out


# -- explain -------------------------------------------------------------------


def render_explain(candidate: Candidate, *, color: bool = False) -> str:
    """Render everything known about one candidate (``siblint explain ID``).

    In order: identity, location and confidence; the ranking features, sorted
    by name; the candidate code; the seed edit before and after; the
    generalized pattern and replacement; the bindings as a table; the evidence;
    the patch.  Nothing is cut except the cells of the bindings table, which
    are squeezed onto one line each so the table stays a table.  A section
    with nothing to show says so instead of disappearing, so the output has
    the same shape for every candidate.
    """
    loc = candidate.location
    seed = candidate.seed

    def section(title: str, body: Sequence[str]) -> list[str]:
        return ["", _paint(title, _BOLD, color), *body]

    out = _key_values(
        [
            ("id", [_field(candidate.id)]),
            ("analysis", [_field(candidate.analysis)]),
            ("location", [_span(loc.path, loc.start_line, loc.end_line, loc.start_col)]),
            ("confidence", [f"{_confidence(candidate):.4f}"]),
            ("message", _block(candidate.message) or ["(none)"]),
        ],
        color,
    )

    if candidate.features:
        names = sorted(candidate.features)
        values = [f"{candidate.features[name]:.4f}" for name in names]
        width = max(len(value) for value in values)
        rows = [
            [_field(name), value.rjust(width)] for name, value in zip(names, values, strict=True)
        ]
        out += section("features:", _indent(_table(rows), 2))
    else:
        out += section("features: (none)", [])

    out += section("candidate:", _code(_snippet(candidate.snippet, loc.start_col)))

    out += section(f"seed edit: {_span(seed.path, seed.start_line, seed.end_line)}", [])
    out.append("  before:")
    out += _code(_block(seed.before))
    out.append("  after:")
    out += _code(_block(seed.after))

    fingerprint = f" (id {_field(seed.pattern_id)})" if seed.pattern_id else ""
    out += section(f"pattern{fingerprint}:", _code(_block(seed.pattern)))
    out += section("replacement:", _code(_block(seed.replacement)))

    if candidate.bindings:
        rows = [["hole", "kind", "seed", "site", "widened"]]
        rows += [
            [
                _field(b.hole),
                _field(b.kind),
                _inline(b.seed, _CELL_WIDTH),
                _inline(b.site, _CELL_WIDTH),
                "yes" if b.widened else "no",
            ]
            for b in candidate.bindings
        ]
        out += section("bindings:", _indent(_table(rows), 2))
    else:
        out += section("bindings: (none)", [])

    if candidate.evidence:
        out += section("evidence:", _indent(_bullets(candidate.evidence, color), 2))
    else:
        out += section("evidence: (none)", [])

    if candidate.patch is not None:
        out += section("patch:", _indent(_patch(candidate.patch, color), 4))
    else:
        out += section("patch: (none)", [])
    return "\n".join(out) + "\n"


def _key_values(pairs: Sequence[tuple[str, Sequence[str]]], color: bool) -> list[str]:
    """``key:  value`` lines with the values in one column; extra value lines hang under it."""
    width = max(len(key) for key, _ in pairs) + 3
    out: list[str] = []
    for key, lines in pairs:
        label = _paint(f"{key}:", _BOLD, color) + " " * (width - len(key) - 1)
        out.append(f"{label}{lines[0]}".rstrip())
        out.extend(_indent(lines[1:], width))
    return out


def _span(path: str, start_line: int, end_line: int, start_col: int | None = None) -> str:
    """``path:line[:col]``, followed by the line range when the span has more than one line."""
    text = f"{_field(path)}:{start_line}"
    if start_col is not None:
        text += f":{start_col + 1}"
    if end_line != start_line:
        text += f" (lines {start_line}-{end_line})"
    return text


def _code(lines: Sequence[str]) -> list[str]:
    """A code block in ``render_explain``; an empty one is labelled rather than left blank."""
    return _indent(lines or ["(empty)"], 4)


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    """Rows as left-aligned columns two spaces apart, padded by display width."""
    widths = [max(_display_width(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        "  ".join(
            cell + " " * (width - _display_width(cell))
            for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    ]


def _display_width(text: str) -> int:
    """Terminal cells ``text`` occupies: two per wide East Asian character, none per mark."""
    return sum(
        0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        for ch in text
    )


# -- shared text helpers -------------------------------------------------------


def _confidence(candidate: Candidate) -> float:
    """Confidence as reported: four decimal places, like the JSON document.

    Levels are derived from this value rather than the raw one, so a consumer
    can never see a result whose level disagrees with its printed confidence.
    """
    return round(candidate.confidence, 4)


def _paint(text: str, code: str, color: bool) -> str:
    """Wrap ``text`` in one SGR attribute; a no-op without ``color`` or visible text."""
    if not color or not code or not text.strip():
        return text
    return f"\x1b[{code}m{text}\x1b[0m"


def _visible(match: re.Match[str]) -> str:
    return match[0].encode("unicode_escape").decode("ascii")


def _line(text: str) -> str:
    """One line of source text, safe to print: control characters become escapes."""
    return _UNSAFE_IN_LINE.sub(_visible, text)


def _field(text: str) -> str:
    """A single-line field (path, id, name), safe to print and guaranteed to stay on its line."""
    return _UNSAFE_IN_FIELD.sub(_visible, text)


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 3] + "..."


def _inline(text: str, width: int) -> str:
    """Possibly multi-line text on one line: whitespace runs collapsed, then clipped."""
    return _field(_clip(" ".join(text.split()), width))


def _block(text: str, *, width: int = 0) -> list[str]:
    """Display lines of a multi-line field.

    Lines are split on ``\\n`` only, which is what the line numbers of the
    model count; a carriage return before it (CRLF files) is dropped.  The
    empty tail a final newline leaves behind is not a line.  A positive
    ``width`` clips longer lines.
    """
    lines = [raw.rstrip("\r") for raw in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return [_line(_clip(raw, width) if width > 0 else raw) for raw in lines]


def _snippet(snippet: str, start_col: int, *, width: int = 0) -> list[str]:
    """Display lines of a snippet whose first line starts at byte column ``start_col``.

    The model stores the exact source span, so the first line has lost its
    indentation while the lines after it still carry theirs.  Those lines are
    shifted left by up to ``start_col`` bytes of leading whitespace, and never
    by more than the shallowest of them has, which gives the snippet the shape
    it has in the file.
    """
    first, *rest = snippet.split("\n")
    indents = [len(line) - len(line.lstrip(" \t")) for line in rest if line.strip()]
    shift = max(0, min([start_col, *indents]))
    return _block("\n".join([first, *(line[shift:] for line in rest)]), width=width)


def _indent(lines: Iterable[str], width: int) -> list[str]:
    """Prefix ``lines`` with ``width`` spaces; blank lines stay empty, without the prefix."""
    pad = " " * width
    return [pad + line if line.strip() else "" for line in lines]


# -- json and sarif ------------------------------------------------------------


def render_json(report: Report) -> str:
    """Render the documented JSON document: ``report.to_json()``, two-space indented.

    This is the versioned schema of ``docs/SCHEMA.md``; the shape is owned by
    the model, not by this function.  Non-ASCII text is written as is (the
    output is UTF-8) except lone surrogates, which are written as ``\\udXXX``
    escapes; a non-finite number raises :class:`ValueError`.
    """
    return _dump(report.to_json())


def render_sarif(report: Report) -> str:
    """Render a SARIF 2.1.0 log with one run and one result per candidate.

    The run declares two rules, ``sibling-site`` (pattern analysis) and
    ``enum-parity`` (parity analysis).  A result is a ``warning`` from
    confidence 0.5 up and a ``note`` below, carries the stable candidate id in
    ``partialFingerprints`` so that code scanning tracks it across pushes,
    points at the seed edit through ``relatedLocations``, and keeps the fields
    SARIF has no place for (confidence, bindings, evidence, patch) in its
    property bag.

    Paths become relative URI references under ``%SRCROOT%``, percent-encoded
    as SARIF requires.  Columns are the model's byte columns made 1-based.
    SARIF counts characters, so on a line with multi-byte characters before
    the span a column points that many characters late; the model does not
    carry the line text needed to convert.
    """
    driver = {
        "name": "siblint",
        "version": report.tool_version,
        "informationUri": _INFORMATION_URI,
        "rules": list(_RULES),
    }
    run = {
        "tool": {"driver": driver},
        "results": [_sarif_result(candidate) for candidate in report.candidates],
    }
    return _dump({"$schema": _SARIF_SCHEMA_URI, "version": _SARIF_VERSION, "runs": [run]})


def _sarif_result(candidate: Candidate) -> dict[str, Any]:
    seed = candidate.seed
    confidence = _confidence(candidate)
    rule_index = _RULE_INDEX.get(candidate.analysis, 0)
    properties: dict[str, Any] = {
        "confidence": confidence,
        "analysis": candidate.analysis,
        "patternId": seed.pattern_id,
        "bindings": [binding.to_json() for binding in candidate.bindings],
        "evidence": list(candidate.evidence),
    }
    if candidate.patch is not None:
        properties["patch"] = candidate.patch
    return {
        "ruleId": _RULES[rule_index]["id"],
        "ruleIndex": rule_index,
        "level": "warning" if confidence >= _WARNING_CONFIDENCE else "note",
        "message": {"text": candidate.message},
        "locations": [{"physicalLocation": _sarif_location(candidate.location)}],
        "partialFingerprints": {_FINGERPRINT_KEY: candidate.id},
        "relatedLocations": [
            {
                "id": 0,
                "message": {"text": "seed edit"},
                "physicalLocation": {
                    "artifactLocation": _sarif_artifact(seed.path),
                    "region": {"startLine": seed.start_line, "endLine": seed.end_line},
                },
            }
        ],
        "properties": properties,
    }


def _sarif_location(loc: Location) -> dict[str, Any]:
    region = {
        "startLine": loc.start_line,
        "startColumn": loc.start_col + 1,
        "endLine": loc.end_line,
    }
    # The end is exclusive in both conventions.  A span that ends with its
    # line's newline has its end at column 0 of the following line, which on
    # ``end_line`` would lie before the start; without ``endColumn`` a region
    # runs to the end of ``endLine``, and that is the same range.
    if loc.end_col > 0 or loc.end_byte == loc.start_byte:
        region["endColumn"] = loc.end_col + 1
    return {"artifactLocation": _sarif_artifact(loc.path), "region": region}


def _sarif_artifact(path: str) -> dict[str, str]:
    # Everything outside the unreserved set is percent-encoded, including ":"
    # (a first segment containing one would otherwise parse as a URI scheme).
    return {"uri": quote(_path_bytes(path), safe="/"), "uriBaseId": _SRCROOT}


def _path_bytes(path: str) -> bytes:
    """The bytes of a file name, as far as a string can tell.

    Paths are decoded with ``surrogateescape``: a byte that is not valid UTF-8
    arrives as a lone surrogate in U+DC80..U+DCFF and becomes that byte again.
    Any other lone surrogate stands for no byte (a Windows file name can hold
    one) and is kept in the generalized UTF-8 form.
    """
    try:
        return path.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return b"".join(
            ch.encode("utf-8", "surrogateescape" if "\udc80" <= ch <= "\udcff" else "surrogatepass")
            for ch in path
        )


_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _dump(document: dict[str, Any]) -> str:
    """Serialize as UTF-8 text: non-ASCII characters as is, lone surrogates escaped.

    A string holds a lone surrogate where the source had a byte that is not
    valid UTF-8 (file names, patches of files in another encoding).  UTF-8
    cannot encode one, a JSON escape can, and a JSON parser gives the same
    string back.
    """
    text = json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", text) + "\n"


# -- github --------------------------------------------------------------------


def render_github(report: Report) -> str:
    """Render GitHub Actions workflow commands, one annotation per candidate.

    Each line is ``::warning file=..,line=..,endLine=..,col=..,title=..::message``
    (``::notice`` below confidence 0.5).  The message is the candidate message,
    its strongest evidence item and the seed reference, joined by escaped line
    breaks.  Values are escaped as the Actions toolkit does, so each command
    stays on one line whatever the repository text contains.  The last line is
    the plain summary of the text format, which the runner prints unchanged.

    The runner keeps the column only for single-line annotations and shows a
    limited number of annotations per step; candidates are emitted in rank
    order, so the ones that survive the limit are the most confident.
    """
    out: list[str] = []
    for candidate in report.candidates:
        loc = candidate.location
        seed = candidate.seed
        confidence = _confidence(candidate)
        command = "warning" if confidence >= _WARNING_CONFIDENCE else "notice"
        properties = {
            "file": loc.path,
            "line": str(loc.start_line),
            "endLine": str(loc.end_line),
            "col": str(loc.start_col + 1),
            "title": f"siblint {candidate.id} (confidence {confidence:.2f})",
        }
        parts = [candidate.message.strip(), *(item.strip() for item in candidate.evidence[:1])]
        parts.append(f"seed: {seed.path}:{seed.start_line}")
        message = "\n".join(part for part in parts if part)
        attributes = ",".join(f"{key}={_gh_property(value)}" for key, value in properties.items())
        out.append(f"::{command} {attributes}::{_gh_data(message)}")
    out.append(_summary(report))
    return "\n".join(out) + "\n"


def _gh_data(text: str) -> str:
    """Escape a workflow command message (``escapeData`` in the Actions toolkit).

    The runner reads UTF-8, which has no lone surrogates; they are shown as
    escapes, like in the text format.
    """
    text = _LONE_SURROGATE.sub(_visible, text)
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _gh_property(text: str) -> str:
    """Escape a workflow command property value (``escapeProperty`` in the Actions toolkit).

    A lone surrogate, the stand-in for a byte of a file name that is not
    UTF-8, becomes U+FFFD: the command syntax cannot carry the byte, and this
    is the name the web interface shows for such a file.
    """
    return _gh_data(_LONE_SURROGATE.sub("\ufffd", text)).replace(":", "%3A").replace(",", "%2C")
