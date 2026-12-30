"""Transplanting a generalized edit to a matched site.

The replacement template of a pattern is instantiated with the candidate's own
bindings and spliced into the candidate file:

``replace``
    the matched child run is replaced by the instantiated after-side;
``insert_after`` / ``insert_before``
    the instantiated text (which carries its separator) is inserted next to
    the neighbouring child;
``delete``
    the matched run is removed together with one adjoining separator.

The patched file is re-parsed, incrementally, from the tree-sitter tree of the
original.  A transplant is accepted only if that parse has no more syntax
errors than the original file and the splice changes more than layout;
otherwise the caller drops the candidate (or keeps it without a patch when the
transplant filter is disabled).
"""

from __future__ import annotations

from dataclasses import dataclass

from siblint.match import Match
from siblint.pattern import (
    SPLICE_DELETE,
    SPLICE_INSERT_AFTER,
    SPLICE_INSERT_BEFORE,
    SPLICE_REPLACE,
    Pattern,
    Ref,
    Template,
    VarRef,
)
from siblint.tree import FlatTree, count_errors

__all__ = [
    "Splice",
    "apply_splice",
    "errors_after",
    "errors_before",
    "instantiate",
    "plan_splice",
    "transplant",
]


@dataclass(frozen=True)
class Splice:
    start: int
    end: int
    text: bytes


def _line_indent(src: bytes, offset: int) -> bytes:
    start = src.rfind(b"\n", 0, offset) + 1
    end = start
    while end < len(src) and src[end] in (0x20, 0x09):
        end += 1
    return src[start:end]


def _rebase(chunk: bytes, seed_base: bytes, site_base: bytes) -> bytes:
    """Re-indent the continuation lines of a literal template chunk."""
    if b"\n" not in chunk or seed_base == site_base:
        return chunk
    lines = chunk.split(b"\n")
    out = [lines[0]]
    for line in lines[1:]:
        if seed_base and line.startswith(seed_base):
            out.append(site_base + line[len(seed_base) :])
        elif not seed_base and line.strip():
            out.append(site_base + line)
        else:
            out.append(line)
    return b"\n".join(out)


def _shift(text: bytes, shift: int, unit: bytes) -> bytes:
    """Indent (``shift > 0``) or dedent the continuation lines of ``text``."""
    if shift == 0 or b"\n" not in text:
        return text
    lines = text.split(b"\n")
    out = [lines[0]]
    for line in lines[1:]:
        if shift > 0:
            out.append(unit * shift + line if line.strip() else line)
        else:
            drop = 0
            while drop < -shift and drop < len(line) and line[drop] in (0x20, 0x09):
                drop += 1
            out.append(line[drop:])
    return b"\n".join(out)


def instantiate(
    template: Template, tree: FlatTree, m: Match, site_base: bytes, crlf: bool
) -> bytes | None:
    """Fill a template with the candidate's text; ``None`` if a part is unbound."""
    out: list[bytes] = []
    unit = b"\t" if site_base.startswith(b"\t") else b" "
    for part in template.parts:
        if isinstance(part, bytes):
            chunk = _rebase(part, template.base_indent, site_base)
            out.append(chunk.replace(b"\n", b"\r\n") if crlf else chunk)
        elif isinstance(part, VarRef):
            node = m.bind.get(part.var)
            if node is None:
                return None
            out.append(tree.raw(node))
        else:
            assert isinstance(part, Ref)
            node = m.node_map.get(part.seed)
            if node is None:
                return None
            out.append(_shift(tree.raw(node), part.shift, unit))
    return b"".join(out)


def plan_splice(pat: Pattern, tree: FlatTree, m: Match) -> Splice | None:
    """Compute the byte-level change that applies ``pat`` at match ``m``."""
    kids = m.kids
    lo = m.lo
    hi = lo + len(pat.focus)
    src = tree.src
    crlf = b"\r\n" in src
    if pat.splice == SPLICE_DELETE:
        if lo > 0:
            return Splice(tree.end[kids[lo - 1]], tree.end[kids[hi - 1]], b"")
        if hi < len(kids):
            return Splice(tree.start[kids[lo]], tree.start[kids[hi]], b"")
        return Splice(tree.start[kids[lo]], tree.end[kids[hi - 1]], b"")
    if pat.template is None:
        return None
    if pat.splice == SPLICE_REPLACE:
        start, end = tree.start[kids[lo]], tree.end[kids[hi - 1]]
        anchor = start
    elif pat.splice == SPLICE_INSERT_AFTER:
        if lo == 0:
            return None
        start = end = tree.end[kids[lo - 1]]
        anchor = tree.start[kids[lo - 1]]
    elif pat.splice == SPLICE_INSERT_BEFORE:
        if lo >= len(kids):
            return None
        start = end = tree.start[kids[lo]]
        anchor = start
    else:
        return None
    text = instantiate(pat.template, tree, m, _line_indent(src, anchor), crlf)
    if text is None:
        return None
    return Splice(start, end, text)


def apply_splice(src: bytes, splice: Splice) -> bytes:
    return src[: splice.start] + splice.text + src[splice.end :]


def transplant(pat: Pattern, tree: FlatTree, m: Match) -> tuple[bytes, Splice] | None:
    """Apply ``pat`` at ``m`` and validate the result by re-parsing.

    Returns the patched file contents and the splice, or ``None`` when the edit
    cannot be instantiated, changes nothing but layout, or leaves the file with
    more syntax errors than it had.
    """
    splice = plan_splice(pat, tree, m)
    if splice is None:
        return None
    src = tree.src
    if _significant(src[splice.start : splice.end]) == _significant(splice.text):
        return None  # only whitespace or punctuation would change
    patched = apply_splice(src, splice)
    if errors_after(tree, patched, splice) > errors_before(tree):
        return None
    return patched, splice


# Bytes that never reach the normalized tree: whitespace and the punctuation
# ``siblint.tree`` drops.
_LAYOUT = b" \t\r\n()[]{},;."


def _significant(text: bytes) -> bytes:
    return text.translate(None, _LAYOUT)


def errors_before(tree: FlatTree) -> int:
    """Syntax errors of the file as it is, counted like :func:`errors_after`."""
    if tree.ts_errors < 0:
        ts = tree.ts if tree.ts is not None else tree.lang.parser.parse(tree.src)
        tree.ts_errors = count_errors(ts)
    return tree.ts_errors


def errors_after(tree: FlatTree, patched: bytes, splice: Splice) -> int:
    """Syntax errors of ``patched``, which is ``tree.src`` with ``splice`` applied.

    The original tree-sitter tree is reused: tree-sitter re-parses only the
    part of the file the splice invalidates, which is what makes validating
    hundreds of candidate transplants in one large file affordable.
    """
    parser = tree.lang.parser
    if tree.ts is None:
        return count_errors(parser.parse(patched))
    src = tree.src
    new_end = splice.start + len(splice.text)
    old = tree.ts.copy()
    old.edit(
        start_byte=splice.start,
        old_end_byte=splice.end,
        new_end_byte=new_end,
        start_point=_point(src, splice.start),
        old_end_point=_point(src, splice.end),
        new_end_point=_point(patched, new_end),
    )
    return count_errors(parser.parse(patched, old))


def _point(src: bytes, offset: int) -> tuple[int, int]:
    """(row, column) of a byte offset, both 0-based, the column in bytes."""
    return src.count(b"\n", 0, offset), offset - (src.rfind(b"\n", 0, offset) + 1)
