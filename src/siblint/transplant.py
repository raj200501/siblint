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

from collections.abc import Sequence
from dataclasses import dataclass

from tree_sitter import Tree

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
    indent_unit,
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
    #: Template variables the site did not bind; ``text`` has the seed's names for them.
    seed_names: tuple[int, ...] = ()


def _line_indent(src: bytes, offset: int) -> bytes:
    start = src.rfind(b"\n", 0, offset) + 1
    end = start
    while end < len(src) and src[end] in (0x20, 0x09):
        end += 1
    return src[start:end]


def _levels(indent: bytes, unit: bytes) -> int | None:
    """How many steps of ``unit`` the whitespace ``indent`` is, if a whole number."""
    if not unit or indent.strip(unit[:1]):
        return None
    count, rest = divmod(len(indent), len(unit))
    return count if rest == 0 else None


def _restep(rest: bytes, seed_unit: bytes, site_unit: bytes) -> bytes:
    """Rewrite the indentation at the start of ``rest`` from seed steps to site steps."""
    if not seed_unit:
        return rest
    body = rest.lstrip(b" \t")
    levels = _levels(rest[: len(rest) - len(body)], seed_unit)
    if not levels:
        return rest
    return site_unit * levels + body


def _rebase(
    chunk: bytes,
    seed_base: bytes,
    site_base: bytes,
    seed_unit: bytes = b"",
    site_unit: bytes = b"",
    continues: bool = False,
) -> bytes:
    """Re-indent the continuation lines of a literal template chunk.

    The seed's base indentation becomes the site's.  What a line is indented
    beyond that is kept as it is, unless ``seed_unit`` is given: then it is
    counted in steps of ``seed_unit`` and written in steps of ``site_unit``.

    ``continues`` says that another part of the template follows the chunk.
    Its last line is then the indentation of that part, and is re-indented
    like a line of code even though it is blank.
    """
    if b"\n" not in chunk or (seed_base == site_base and not seed_unit):
        return chunk
    lines = chunk.split(b"\n")
    out = [lines[0]]
    last = len(lines) - 1
    for index, line in enumerate(lines[1:], 1):
        if seed_base and line.startswith(seed_base):
            out.append(site_base + _restep(line[len(seed_base) :], seed_unit, site_unit))
        elif not seed_base and (line.strip() or (continues and index == last)):
            out.append(site_base + _restep(line, seed_unit, site_unit))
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
    template: Template,
    tree: FlatTree,
    m: Match,
    site_base: bytes,
    crlf: bool,
    defaults: Sequence[bytes] = (),
    seed_names: list[int] | None = None,
) -> bytes | None:
    """Fill a template with the candidate's text; ``None`` if a part is unbound.

    A variable the candidate does not bind takes its text from ``defaults``
    (indexed by variable) when that has one, and is recorded in ``seed_names``.
    This is a name the edit introduced that also occurs in the seed's context:
    a site whose context lacks it has nothing to rename it to.
    """
    out: list[bytes] = []
    unit = b"\t" if site_base.startswith(b"\t") else b" "
    # A file indented with tabs and one indented with spaces count a level of
    # nesting differently.  Only then is indentation translated; two files
    # that both use spaces keep the seed's widths, because the step of a file
    # is a guess and a wrong one would spoil a transplant that is fine as is.
    seed_unit = template.indent_unit
    site_unit = indent_unit(tree.src) if seed_unit else b""
    if not site_unit or (seed_unit == b"\t") == (site_unit == b"\t"):
        seed_unit = site_unit = b""
    last = len(template.parts) - 1
    for index, part in enumerate(template.parts):
        if isinstance(part, bytes):
            chunk = _rebase(
                part, template.base_indent, site_base, seed_unit, site_unit, index < last
            )
            out.append(chunk.replace(b"\n", b"\r\n") if crlf else chunk)
        elif isinstance(part, VarRef):
            node = m.bind.get(part.var)
            if node is not None:
                out.append(tree.raw(node))
            elif part.var < len(defaults) and defaults[part.var]:
                out.append(defaults[part.var])
                if seed_names is not None and part.var not in seed_names:
                    seed_names.append(part.var)
            else:
                return None
        else:
            assert isinstance(part, Ref)
            node = m.node_map.get(part.seed)
            if node is None:
                return None
            shift, step = part.shift, unit
            levels = _levels(seed_unit[:1] * abs(shift), seed_unit)
            if levels:
                # The seed moved this code by whole levels: move it by as many here.
                shift, step = (levels, site_unit) if shift > 0 else (-levels * len(site_unit), unit)
            out.append(_shift(tree.raw(node), shift, step))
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
    seed_names: list[int] = []
    defaults = [var.raw for var in pat.vars]
    text = instantiate(pat.template, tree, m, _line_indent(src, anchor), crlf, defaults, seed_names)
    if text is None:
        return None
    return Splice(start, end, text, tuple(seed_names))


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
    old = src[splice.start : splice.end]
    if old == splice.text:
        return None
    patched = apply_splice(src, splice)
    reparsed = _reparse(tree, patched, splice)
    if count_errors(reparsed) > errors_before(tree):
        return None
    # Text that differs in more than whitespace has different tokens.  Text
    # that differs only in whitespace is usually the same code laid out
    # differently, but not always (a string literal, Python indentation), so
    # the two syntax trees decide.
    if old.translate(None, _SPACE) == splice.text.translate(None, _SPACE) and _same_syntax(
        tree, reparsed, patched, splice
    ):
        return None
    return patched, splice


_SPACE = b" \t\r\n"


def _same_syntax(tree: FlatTree, reparsed: Tree, patched: bytes, splice: Splice) -> bool:
    """Whether the splice left every syntax node it overlaps as it was."""
    original = tree.ts if tree.ts is not None else tree.lang.parser.parse(tree.src)
    return _overlapping(original, tree.src, splice.start, splice.end) == _overlapping(
        reparsed, patched, splice.start, splice.start + len(splice.text)
    )


def _overlapping(ts: Tree, src: bytes, lo: int, hi: int) -> list[tuple[str, bytes | int]]:
    """The syntax nodes that overlap ``src[lo:hi]``, in document order: a
    token with its text, an inner node with its number of children."""
    out: list[tuple[str, bytes | int]] = []
    stack = [ts.root_node]
    while stack:
        node = stack.pop()
        if node.end_byte <= lo or node.start_byte >= hi:
            continue
        if node.child_count == 0:
            out.append((node.type, src[node.start_byte : node.end_byte]))
        else:
            out.append((node.type, node.child_count))
            stack.extend(reversed(node.children))
    return out


def errors_before(tree: FlatTree) -> int:
    """Syntax errors of the file as it is, counted like :func:`errors_after`."""
    if tree.ts_errors < 0:
        ts = tree.ts if tree.ts is not None else tree.lang.parser.parse(tree.src)
        tree.ts_errors = count_errors(ts)
    return tree.ts_errors


def errors_after(tree: FlatTree, patched: bytes, splice: Splice) -> int:
    """Syntax errors of ``patched``, which is ``tree.src`` with ``splice`` applied."""
    return count_errors(_reparse(tree, patched, splice))


def _reparse(tree: FlatTree, patched: bytes, splice: Splice) -> Tree:
    """The tree-sitter tree of ``patched``, which is ``tree.src`` with ``splice`` applied.

    The original tree-sitter tree is reused: tree-sitter re-parses only the
    part of the file the splice invalidates, which is what makes validating
    hundreds of candidate transplants in one large file affordable.
    """
    parser = tree.lang.parser
    if tree.ts is None:
        return parser.parse(patched)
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
    return parser.parse(patched, old)


def _point(src: bytes, offset: int) -> tuple[int, int]:
    """(row, column) of a byte offset, both 0-based, the column in bytes."""
    return src.count(b"\n", 0, offset), offset - (src.rfind(b"\n", 0, offset) + 1)
