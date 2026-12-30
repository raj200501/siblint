"""Generalizing one edit into a structural pattern and a replacement template.

An :class:`~siblint.treediff.Edit` says "children ``b_nodes`` of this parent
became ``a_nodes``".  ``generalize`` turns the *before* side into a pattern
that other code can be matched against, and the *after* side into a template
that can be instantiated at each match:

**Defect signature.**  Focus nodes the edit deletes or rewrites keep their
kind, shape and text (role ``SIG``).  A site can only be a sibling if it
contains this exact structure.

**Typed holes.**  A subtree of the focus that survives into the after side
unchanged, and every identifier or literal of the surrounding context, is
*kept* (role ``KEEP``).  Kept identifier and literal leaves become holes typed
by their node kind.  Holes are variables keyed by ``(kind, text)``: two
occurrences of the same name are the same variable, so the pattern is
non-linear and a match must bind them consistently.

**Context ring.**  The pattern also records up to ``ring`` enclosing
ancestors (kind, the field the path goes through, and small neighbouring
subtrees) and the siblings next to the focus.  The ring is never a hard
constraint; it is scored, and it supplies bindings for names that the
replacement needs but the focus does not mention.

This is anti-unification with one example: the seed is generalized exactly
where an alpha-renamed or re-literalled copy could differ, and nowhere the
edit itself depends on.  ``anti_unify`` implements the two-example case and is
used to explain a match (the least general generalization of seed and
candidate) and to merge several seeds of the same edit.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from functools import lru_cache

from siblint.langs import CLS_IDENT, CLS_LITERAL, Lang
from siblint.tree import FlatTree
from siblint.treediff import Edit

__all__ = [
    "KEEP",
    "SIG",
    "ANode",
    "GeneralizeOptions",
    "PNode",
    "Pattern",
    "Ref",
    "RingLevel",
    "Template",
    "Var",
    "VarRef",
    "anti_unify",
    "generalize",
]

SIG = 1
KEEP = 2

MODE_REPLACE = "replace"
MODE_INSERT = "insert"
MODE_DELETE = "delete"

SPLICE_REPLACE = "replace"
SPLICE_INSERT_AFTER = "insert_after"
SPLICE_INSERT_BEFORE = "insert_before"
SPLICE_DELETE = "delete"

POS_END = "end"
POS_START = "start"
POS_ANCHORED = "anchored"
POS_BETWEEN = "between"


@dataclass(frozen=True)
class GeneralizeOptions:
    ring: int = 3  # number of enclosing ancestors kept as context
    max_focus_nodes: int = 160  # larger before-sides are not generalized
    max_after_nodes: int = 320
    max_context_nodes: int = 48  # larger context subtrees are kept as a kind only
    sibling_window: int = 2  # neighbours kept on each side at every level


class PNode:
    """One node of a pattern."""

    __slots__ = (
        "children",
        "field",
        "kind",
        "leaf",
        "opaque",
        "role",
        "seed",
        "sh",
        "th",
        "var",
        "weight",
    )

    def __init__(
        self,
        kind: int,
        fld: int,
        role: int,
        seed: int,
        th: int,
        sh: int,
        leaf: bool,
        var: int = -1,
        children: tuple[PNode, ...] = (),
        opaque: bool = False,
    ) -> None:
        self.kind = kind
        self.field = fld
        self.role = role
        self.seed = seed  # node id in the seed's before tree
        self.th = th
        self.sh = sh
        self.leaf = leaf
        self.var = var  # variable index for holes, else -1
        self.children = children
        self.opaque = opaque  # context subtree kept as a kind only
        self.weight: int = 1 + sum(c.weight for c in children)

    def walk(self) -> list[PNode]:
        out: list[PNode] = []
        stack = [self]
        while stack:
            n = stack.pop()
            out.append(n)
            stack.extend(reversed(n.children))
        return out


@dataclass(frozen=True)
class Var:
    """A typed hole: every kept leaf with this kind and text."""

    index: int
    kind: int
    text: str
    th: int  # leaf hash at the seed
    in_focus: bool
    raw: bytes = b""  # the seed's bytes, the template's default for an unbound hole

    @property
    def name(self) -> str:
        return f"${self.index + 1}"


@dataclass(frozen=True)
class RingLevel:
    kind: int  # kind of the ancestor
    field: int  # field of the child on the path to the focus
    siblings: tuple[tuple[int, PNode], ...]  # (relative offset, context subtree)


@dataclass(frozen=True)
class Ref:
    """Template part: the candidate text matched to pattern node ``seed``."""

    seed: int
    shift: int  # indentation change of that subtree between before and after


@dataclass(frozen=True)
class VarRef:
    """Template part: the candidate's binding of a variable."""

    var: int


@dataclass(frozen=True)
class Template:
    parts: tuple[bytes | Ref | VarRef, ...]
    base_indent: bytes  # indentation of the seed line the replacement starts on
    #: One level of indentation in the seed's file (see :func:`indent_unit`).
    indent_unit: bytes = b""

    def variables(self) -> frozenset[int]:
        return frozenset(p.var for p in self.parts if isinstance(p, VarRef))


@dataclass(frozen=True)
class ANode:
    """After-side pattern used to recognise sites that already have the fix."""

    kind: int
    th: int  # exact hash for concrete leaves
    mode: int  # 0 concrete, 1 bound variable, 2 free literal, 3 wildcard
    var: int = -1
    children: tuple[ANode, ...] = ()


@dataclass
class Pattern:
    lang: Lang
    path: str
    mode: str
    splice: str
    parent_kind: int
    focus: tuple[PNode, ...]
    siblings: tuple[tuple[int, PNode], ...]
    ring: tuple[RingLevel, ...]
    vars: tuple[Var, ...]
    template: Template | None
    after_check: tuple[ANode, ...]
    # insertion placement
    insert_pos: str = ""
    require_left: bool = False
    require_right: bool = False
    edge_insert: bool = False  # the seed inserted at the start or end of its container
    # provenance
    seed_parent: int = -1
    seed_parent_start: int = -1  # byte offset of the seed's parent node
    seed_lo: int = 0
    seed_span: tuple[int, int] = (0, 0)  # byte span of the edit on the before side
    seed_lines: tuple[int, int] = (0, 0)
    before_text: str = ""
    after_text: str = ""
    rendered: str = ""
    rendered_replacement: str = ""
    fingerprint: str = ""
    n_sig: int = 0  # number of concrete (signature) nodes in the focus
    sig_tokens: tuple[int, ...] = ()  # text hashes of concrete name/literal leaves
    sig_token_texts: tuple[str, ...] = ()
    sig_token_bytes: tuple[bytes, ...] = ()
    notes: list[str] = field(default_factory=list)

    @property
    def focus_weight(self) -> int:
        return sum(p.weight for p in self.focus)


class _Builder:
    def __init__(self, t1: FlatTree, opts: GeneralizeOptions) -> None:
        self.t = t1
        self.opts = opts
        self.var_index: dict[tuple[int, bytes], int] = {}
        self.vars: list[Var] = []
        self.in_focus = True

    def var_for(self, n: int) -> int:
        t = self.t
        key = (t.kind[n], t.raw(n))
        idx = self.var_index.get(key)
        if idx is None:
            idx = len(self.vars)
            self.var_index[key] = idx
            self.vars.append(Var(idx, t.kind[n], t.text(n), t.th[n], self.in_focus, t.raw(n)))
        return idx

    def keep(self, n: int) -> PNode:
        t = self.t
        if t.is_leaf(n):
            var = self.var_for(n) if t.cls[n] in (CLS_IDENT, CLS_LITERAL) else -1
            return PNode(t.kind[n], t.field[n], KEEP, n, t.th[n], t.sh[n], True, var)
        kids = tuple(self.keep(c) for c in t.children(n))
        return PNode(t.kind[n], t.field[n], KEEP, n, t.th[n], t.sh[n], False, -1, kids)

    def context(self, n: int) -> PNode:
        t = self.t
        if t.size(n) > self.opts.max_context_nodes:
            return PNode(t.kind[n], t.field[n], KEEP, n, t.th[n], t.sh[n], False, opaque=True)
        return self.keep(n)

    def focus(self, n: int, survives: set[int]) -> PNode:
        t = self.t
        if t.th[n] in survives:
            return self.keep(n)
        if t.is_leaf(n):
            return PNode(t.kind[n], t.field[n], SIG, n, t.th[n], t.sh[n], True)
        kids = tuple(self.focus(c, survives) for c in t.children(n))
        return PNode(t.kind[n], t.field[n], SIG, n, t.th[n], t.sh[n], False, -1, kids)

    def neighbours(self, kids: list[int], lo: int, hi: int) -> tuple[tuple[int, PNode], ...]:
        """Context subtrees left of ``kids[lo]`` and right of ``kids[hi - 1]``."""
        out: list[tuple[int, PNode]] = []
        w = self.opts.sibling_window
        for off in range(1, w + 1):
            if lo - off >= 0:
                out.append((-off, self.context(kids[lo - off])))
            if hi + off - 1 < len(kids):
                out.append((off, self.context(kids[hi + off - 1])))
        out.sort(key=lambda item: (abs(item[0]), item[0]))
        return tuple(out)


def generalize(
    lang: Lang,
    path: str,
    t1: FlatTree,
    t2: FlatTree,
    edit: Edit,
    opts: GeneralizeOptions | None = None,
) -> Pattern | str:
    """Generalize ``edit`` into a :class:`Pattern`.

    Returns a short reason string instead when the edit cannot be generalized
    (whole-file change, syntax errors in the edited region, too large).
    """
    opts = opts or GeneralizeOptions()
    if edit.parent_b < 0:
        return "whole_file"
    b_nodes, a_nodes = edit.b_nodes, edit.a_nodes
    err = lang.error_id
    for tree, nodes in ((t1, b_nodes), (t2, a_nodes)):
        for n in nodes:
            if any(tree.kind[j] == err for j in range(n, tree.nxt[n])):
                return "syntax_error"
    if t1.kind[edit.parent_b] == err:
        return "syntax_error"
    if sum(t1.size(n) for n in b_nodes) > opts.max_focus_nodes:
        return "too_large"
    if sum(t2.size(n) for n in a_nodes) > opts.max_after_nodes:
        return "too_large"

    builder = _Builder(t1, opts)
    survives: set[int] = set()
    for n in a_nodes:
        survives.update(t2.th[n : t2.nxt[n]])
    focus = tuple(builder.focus(n, survives) for n in b_nodes)
    builder.in_focus = False

    kids_b = t1.children(edit.parent_b)
    kids_a = t2.children(edit.parent_a)
    lo, hi = edit.b_lo, edit.b_lo + len(b_nodes)
    a_lo, a_hi = edit.a_lo, edit.a_lo + len(a_nodes)

    siblings = builder.neighbours(kids_b, lo, hi) if opts.sibling_window else ()
    ring: list[RingLevel] = []
    node = edit.parent_b
    for _ in range(opts.ring):
        up = t1.parent[node]
        if up <= 0:
            break
        up_kids = t1.children(up)
        pos = up_kids.index(node)
        ring.append(
            RingLevel(t1.kind[up], t1.field[node], builder.neighbours(up_kids, pos, pos + 1))
        )
        if lang.scope[t1.kind[up]]:
            break
        node = up

    # Which pattern nodes can the template refer to?  Internal kept subtrees,
    # focus first so that the edit's own material wins over lookalikes nearby.
    ref_targets: dict[int, int] = {}

    def collect(p: PNode) -> None:
        if p.role != KEEP or p.opaque:
            for c in p.children:
                collect(c)
            return
        if not p.leaf:
            ref_targets.setdefault(p.th, p.seed)
        for c in p.children:
            collect(c)

    for p in focus:
        collect(p)
    for _, p in siblings:
        collect(p)
    for level in ring:
        for _, p in level.siblings:
            collect(p)

    mode = MODE_REPLACE
    splice = SPLICE_REPLACE
    template: Template | None = None
    insert_pos = ""
    require_left = require_right = False
    edge_insert = False
    if not a_nodes:
        mode, splice = MODE_DELETE, SPLICE_DELETE
        after_span = (0, 0)
    elif b_nodes:
        after_span = (t2.start[a_nodes[0]], t2.end[a_nodes[-1]])
        template = _template(builder, t1, t2, a_nodes, after_span, a_nodes[0], ref_targets)
    else:
        mode = MODE_INSERT
        has_left = lo > 0
        has_right = lo < len(kids_b)
        edge_insert = not (has_left and has_right)
        if has_left and a_lo > 0:
            splice = SPLICE_INSERT_AFTER
            after_span = (t2.end[kids_a[a_lo - 1]], t2.end[a_nodes[-1]])
            indent_anchor = kids_a[a_lo - 1]
        elif has_right and a_hi < len(kids_a):
            splice = SPLICE_INSERT_BEFORE
            after_span = (t2.start[a_nodes[0]], t2.start[kids_a[a_hi]])
            indent_anchor = kids_a[a_hi]
        else:
            return "unanchored_insert"
        template = _template(builder, t1, t2, a_nodes, after_span, indent_anchor, ref_targets)
        used = template.variables()
        left_vars = _vars_of(siblings, -1)
        right_vars = _vars_of(siblings, 1)
        share_left = has_left and bool(used & left_vars)
        share_right = has_right and bool(used & right_vars)
        if share_left or share_right:
            insert_pos = POS_ANCHORED
            require_left, require_right = share_left, share_right
        elif not has_right:
            insert_pos = POS_END
        elif not has_left:
            insert_pos = POS_START
        else:
            insert_pos = POS_BETWEEN
            require_left = require_right = True

    n_sig = 0
    sig_tokens: list[int] = []
    sig_texts: list[str] = []
    sig_raw: list[bytes] = []
    for p in focus:
        for q in p.walk():
            if q.role == SIG:
                n_sig += 1
                if q.leaf and t1.cls[q.seed] in (CLS_IDENT, CLS_LITERAL):
                    sig_tokens.append(q.th)
                    sig_texts.append(t1.text(q.seed))
                    sig_raw.append(t1.raw(q.seed))

    after_check: tuple[ANode, ...] = ()
    if mode == MODE_INSERT or (mode == MODE_REPLACE and n_sig == 0):
        bound = {(v.kind, v.text.encode("utf-8", "replace")): v.index for v in builder.vars}
        kept = {p.th for p in ref_targets_nodes(focus, siblings, ring)}
        after_check = tuple(_after_node(t2, n, bound, kept) for n in a_nodes)

    if b_nodes:
        seed_span = (t1.start[b_nodes[0]], t1.end[b_nodes[-1]])
    else:
        at = t1.end[kids_b[lo - 1]] if lo > 0 else t1.start[kids_b[lo]]
        seed_span = (at, at)
    first_line = t1.line_of_byte(seed_span[0])
    last_line = t1.line_of_byte(max(seed_span[0], seed_span[1] - 1))

    pat = Pattern(
        lang=lang,
        path=path,
        mode=mode,
        splice=splice,
        parent_kind=t1.kind[edit.parent_b],
        focus=focus,
        siblings=siblings,
        ring=tuple(ring),
        vars=tuple(builder.vars),
        template=template,
        after_check=after_check,
        insert_pos=insert_pos,
        require_left=require_left,
        require_right=require_right,
        edge_insert=edge_insert,
        seed_parent=edit.parent_b,
        seed_parent_start=t1.start[edit.parent_b],
        seed_lo=lo,
        seed_span=seed_span,
        seed_lines=(first_line, last_line),
        before_text=t1.src[seed_span[0] : seed_span[1]].decode("utf-8", "replace"),
        after_text=(
            t2.src[t2.start[a_nodes[0]] : t2.end[a_nodes[-1]]].decode("utf-8", "replace")
            if a_nodes
            else ""
        ),
        n_sig=n_sig,
        sig_tokens=tuple(sig_tokens),
        sig_token_texts=tuple(sig_texts),
        sig_token_bytes=tuple(sig_raw),
    )
    pat.rendered = _render_pattern(pat, t1, kids_b)
    pat.rendered_replacement = _render_template(pat, t1)
    pat.fingerprint = _fingerprint(pat, t1)
    return pat


def ref_targets_nodes(
    focus: tuple[PNode, ...],
    siblings: tuple[tuple[int, PNode], ...],
    ring: list[RingLevel],
) -> list[PNode]:
    """Every kept, non-opaque internal pattern node (candidates for ``Ref``)."""
    out: list[PNode] = []
    roots = [*focus, *(p for _, p in siblings)]
    for level in ring:
        roots.extend(p for _, p in level.siblings)
    for root in roots:
        for q in root.walk():
            if q.role == KEEP and not q.leaf and not q.opaque:
                out.append(q)
    return out


def _vars_of(siblings: tuple[tuple[int, PNode], ...], offset: int) -> frozenset[int]:
    for off, p in siblings:
        if off == offset:
            return frozenset(q.var for q in p.walk() if q.var >= 0)
    return frozenset()


@lru_cache(maxsize=32)
def indent_unit(src: bytes) -> bytes:
    """One level of indentation in ``src``: a tab or a run of spaces.

    Empty when no line of ``src`` is indented.  For spaces it is the most
    common increase in indentation from one line to the next; the smallest
    indentation would be thrown off by aligned continuation lines and by the
    one-space indentation of block comments.
    """
    tabs = spaces = 0
    steps: dict[int, int] = {}
    previous = 0
    for line in src.split(b"\n"):
        body = line.lstrip(b" \t")
        if not body.strip():
            continue
        indent = line[: len(line) - len(body)]
        if indent.startswith(b"\t"):
            tabs += 1
            previous = -1
            continue
        width = len(indent)
        if width:
            spaces += 1
        if 0 <= previous < width:
            steps[width - previous] = steps.get(width - previous, 0) + 1
        previous = width
    if tabs > spaces:
        return b"\t"
    if not steps:
        return b""
    return b" " * max(steps, key=lambda width: (steps[width], -width))


def _line_indent(tree: FlatTree, offset: int) -> bytes:
    start = tree.line_start(tree.line_of_byte(offset))
    end = start
    src = tree.src
    while end < len(src) and src[end] in (0x20, 0x09):
        end += 1
    return src[start:end]


def _template(
    builder: _Builder,
    t1: FlatTree,
    t2: FlatTree,
    a_nodes: tuple[int, ...],
    span: tuple[int, int],
    indent_anchor: int,
    ref_targets: dict[int, int],
) -> Template:
    subs: list[tuple[int, int, Ref | VarRef]] = []
    var_index = builder.var_index
    stack = list(reversed(a_nodes))
    while stack:
        y = stack.pop()
        if t2.is_leaf(y):
            if t2.cls[y] in (CLS_IDENT, CLS_LITERAL):
                v = var_index.get((t2.kind[y], t2.raw(y)))
                if v is not None:
                    subs.append((t2.start[y], t2.end[y], VarRef(v)))
            continue
        seed = ref_targets.get(t2.th[y])
        if seed is not None:
            shift = len(_line_indent(t2, t2.start[y])) - len(_line_indent(t1, t1.start[seed]))
            subs.append((t2.start[y], t2.end[y], Ref(seed, shift)))
            continue
        stack.extend(reversed(t2.children(y)))
    subs.sort(key=lambda s: s[0])
    parts: list[bytes | Ref | VarRef] = []
    pos = span[0]
    src = t2.src
    for start, end, item in subs:
        if start < pos or end > span[1]:
            continue
        if start > pos:
            parts.append(src[pos:start].replace(b"\r\n", b"\n"))
        parts.append(item)
        pos = end
    if pos < span[1]:
        parts.append(src[pos : span[1]].replace(b"\r\n", b"\n"))
    return Template(tuple(parts), _line_indent(t2, t2.start[indent_anchor]), indent_unit(src))


def _after_node(t2: FlatTree, n: int, bound: dict[tuple[int, bytes], int], kept: set[int]) -> ANode:
    if not t2.is_leaf(n) and t2.th[n] in kept:
        return ANode(t2.kind[n], t2.th[n], 3)
    if t2.is_leaf(n):
        cls = t2.cls[n]
        if cls in (CLS_IDENT, CLS_LITERAL):
            v = bound.get((t2.kind[n], t2.raw(n)))
            if v is not None:
                return ANode(t2.kind[n], t2.th[n], 1, v)
            if cls == CLS_LITERAL:
                return ANode(t2.kind[n], t2.th[n], 2)
        return ANode(t2.kind[n], t2.th[n], 0)
    kids = tuple(_after_node(t2, c, bound, kept) for c in t2.children(n))
    return ANode(t2.kind[n], t2.th[n], 0, -1, kids)


# -- rendering and fingerprints --------------------------------------------


def _render_span(pat: Pattern, t1: FlatTree, start: int, end: int, roots: list[PNode]) -> str:
    """Seed source in ``[start, end)`` with every hole replaced by its name."""
    subs: list[tuple[int, int, str]] = []
    for root in roots:
        for q in root.walk():
            if q.var >= 0:
                subs.append((t1.start[q.seed], t1.end[q.seed], pat.vars[q.var].name))
    subs.sort()
    out: list[str] = []
    pos = start
    for s, e, name in subs:
        if s < pos or e > end:
            continue
        out.append(t1.src[pos:s].decode("utf-8", "replace"))
        out.append(name)
        pos = e
    out.append(t1.src[pos:end].decode("utf-8", "replace"))
    return "".join(out)


def _render_pattern(pat: Pattern, t1: FlatTree, kids_b: list[int]) -> str:
    if pat.focus:
        start, end = pat.seed_span
        return _render_span(pat, t1, start, end, list(pat.focus))
    # Insertion: show the anchoring neighbours around the insertion point.
    left = next((p for off, p in pat.siblings if off == -1), None)
    right = next((p for off, p in pat.siblings if off == 1), None)
    pieces: list[str] = []
    if left is not None and not left.opaque:
        pieces.append(_render_span(pat, t1, t1.start[left.seed], t1.end[left.seed], [left]))
    pieces.append("<insert>")
    if right is not None and not right.opaque:
        pieces.append(_render_span(pat, t1, t1.start[right.seed], t1.end[right.seed], [right]))
    return " ".join(pieces)


def _render_template(pat: Pattern, t1: FlatTree) -> str:
    if pat.template is None:
        return ""
    out: list[str] = []
    by_seed: dict[int, PNode] = {}
    roots = [*pat.focus, *(p for _, p in pat.siblings)]
    for level in pat.ring:
        roots.extend(p for _, p in level.siblings)
    for root in roots:
        for q in root.walk():
            by_seed.setdefault(q.seed, q)
    for part in pat.template.parts:
        if isinstance(part, bytes):
            out.append(part.decode("utf-8", "replace"))
        elif isinstance(part, VarRef):
            out.append(pat.vars[part.var].name)
        else:
            hit = by_seed.get(part.seed)
            if hit is None:
                out.append(t1.text(part.seed))
            else:
                out.append(_render_span(pat, t1, t1.start[hit.seed], t1.end[hit.seed], [hit]))
    return "".join(out).strip("\n")


def _shape_key(p: PNode, lang: Lang, t1: FlatTree, out: list[str]) -> None:
    name = lang.kind_names[p.kind]
    if p.opaque:
        out.append(f"<{name}>")
    elif p.leaf:
        if p.var >= 0:
            out.append(f"${p.var}:{name}")
        else:
            out.append(f"{name}={t1.text(p.seed)!r}")
    else:
        out.append(f"({name}{'!' if p.role == SIG else ''}")
        for c in p.children:
            out.append(" ")
            _shape_key(c, lang, t1, out)
        out.append(")")


def _fingerprint(pat: Pattern, t1: FlatTree) -> str:
    """Stable identity of the generalized edit (independent of line numbers)."""
    lang = pat.lang
    out: list[str] = [lang.name, pat.mode, pat.splice, lang.kind_names[pat.parent_kind], "|"]
    for p in pat.focus:
        _shape_key(p, lang, t1, out)
        out.append(";")
    out.append("|")
    for level in pat.ring:
        out.append(lang.kind_names[level.kind])
        out.append(">")
    out.append("|")
    out.append(pat.rendered_replacement)
    out.append("|")
    out.append(pat.insert_pos)
    return hashlib.sha256("".join(out).encode("utf-8", "replace")).hexdigest()[:12]


# -- two-example anti-unification ------------------------------------------


@dataclass(frozen=True)
class Generalization:
    """Least general generalization of two subtrees.

    ``term`` is a nested tuple ``(kind_name, child, ...)`` in which leaves are
    ``(kind_name, text)`` and disagreements are ``("?", index)``.  ``holes``
    lists, per hole index, the pair of source texts it stands for.
    """

    term: tuple[object, ...]
    holes: tuple[tuple[str, str], ...]

    @property
    def is_ground(self) -> bool:
        return not self.holes


def anti_unify(ta: FlatTree, a: int, tb: FlatTree, b: int) -> Generalization:
    """Anti-unify the subtree ``a`` of ``ta`` with the subtree ``b`` of ``tb``.

    Classic first-order anti-unification (Plotkin, Reynolds): descend while the
    two terms have the same kind and arity, and introduce a variable where
    they disagree.  The same pair of disagreeing subterms always gets the same
    variable, which makes the result the *least* general generalization and
    exposes consistent renamings as repeated holes.
    """
    holes: dict[tuple[int, int], int] = {}
    texts: list[tuple[str, str]] = []

    def hole(x: int, y: int) -> tuple[object, ...]:
        key = (ta.th[x], tb.th[y])
        idx = holes.get(key)
        if idx is None:
            idx = len(texts)
            holes[key] = idx
            texts.append((ta.text(x), tb.text(y)))
        return ("?", idx)

    def rec(x: int, y: int) -> tuple[object, ...]:
        if ta.kind[x] != tb.kind[y]:
            return hole(x, y)
        name = ta.kind_name(x)
        leaf_x, leaf_y = ta.is_leaf(x), tb.is_leaf(y)
        if leaf_x or leaf_y:
            if leaf_x and leaf_y and ta.th[x] == tb.th[y]:
                return (name, ta.text(x))
            return hole(x, y)
        cx, cy = ta.children(x), tb.children(y)
        if len(cx) != len(cy):
            return hole(x, y)
        return (name, *(rec(p, q) for p, q in zip(cx, cy, strict=True)))

    term = rec(a, b)
    return Generalization(term, tuple(texts))
