"""Matching a generalized pattern against a tree.

A match is a constrained anti-unification of the seed's before-side with a
candidate site:

* signature nodes (``SIG``) must be present verbatim: same kind, same number
  of children, same text for concrete leaves;
* kept nodes (``KEEP``) may differ.  A typed hole binds a leaf of the same
  kind; with ``widen`` it may also bind a whole subtree (``x`` generalizes to
  ``self.x``), and a kept internal node may match a node of the same kind
  whose children line up only partially;
* every occurrence of a variable must bind the same text (non-linear
  matching).  In the focus an inconsistent binding rejects the site; in the
  context ring it only costs similarity;
* the context ring never rejects a site.  Each level contributes the fraction
  of its pattern that was matched, and stops contributing at the first
  ancestor whose kind differs.

The result records, for every matched pattern node, the candidate node it
landed on, so that the replacement template can be instantiated with the
candidate's own text.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from siblint.langs import CLS_TOKEN
from siblint.pattern import (
    KEEP,
    MODE_INSERT,
    POS_END,
    POS_START,
    SIG,
    ANode,
    Pattern,
    PNode,
)
from siblint.tree import FlatTree

__all__ = ["Match", "MatchOptions", "find_matches"]

_WIDENED_CREDIT = 0.5
_LEVEL_WEIGHTS = (1.0, 0.7, 0.5, 0.35, 0.25, 0.2)


@dataclass(frozen=True)
class MatchOptions:
    widen: bool = True  # holes may bind subtrees; kept nodes may align partially
    consistent: bool = True  # enforce non-linear (consistent) bindings
    use_ring: bool = True  # score the context ring
    max_matches: int = 20000  # safety cap per (pattern, file)


@dataclass
class Match:
    parent: int  # candidate node matched to the edit's parent
    lo: int  # child position where the focus (or insertion point) starts
    kids: list[int]
    node_map: dict[int, int] = field(default_factory=dict)  # seed node -> candidate node
    bind: dict[int, int] = field(default_factory=dict)  # variable -> candidate node
    widened: set[int] = field(default_factory=set)
    focus_credit: float = 0.0
    level_credit: list[float] = field(default_factory=list)
    level_weight: list[float] = field(default_factory=list)
    exact_shape: bool = True  # no widening or partial alignment in the focus
    conflicts: int = 0  # inconsistent bindings seen in the context


class _State:
    __slots__ = ("consistent", "fatal", "in_focus", "m", "tree", "widen")

    def __init__(self, tree: FlatTree, m: Match, opts: MatchOptions) -> None:
        self.tree = tree
        self.m = m
        self.widen = opts.widen
        self.consistent = opts.consistent
        self.in_focus = True  # binding conflicts are fatal while matching the focus
        self.fatal = False

    def bind(self, var: int, c: int) -> bool:
        m = self.m
        prev = m.bind.get(var)
        if prev is None:
            m.bind[var] = c
            return True
        if not self.consistent:
            return True
        return self.tree.th[prev] == self.tree.th[c]


def _keep(p: PNode, c: int, st: _State, hard: bool) -> float | None:
    """Match kept pattern node ``p`` against candidate node ``c``.

    Returns the matched weight (``<= p.weight``), or ``None`` when ``hard`` is
    set and the node cannot be matched at all.  An inconsistent binding while
    matching the focus sets ``st.fatal`` regardless of ``hard``.
    """
    t = st.tree
    m = st.m
    if p.opaque:
        if t.kind[c] != p.kind:
            return None if hard else 0.0
        m.node_map[p.seed] = c
        return 1.0
    if p.leaf:
        if p.var >= 0:
            same = t.kind[c] == p.kind and t.is_leaf(c)
            if not same and (not st.widen or t.cls[c] == CLS_TOKEN or t.field[c] != p.field):
                # A hole stands for a name, a literal or an expression in the
                # same syntactic role: never for an operator or keyword.
                return None if hard else 0.0
            if not st.bind(p.var, c):
                if st.in_focus:
                    st.fatal = True
                else:
                    m.conflicts += 1
                return None if hard else 0.0
            m.node_map[p.seed] = c
            if same:
                return 1.0
            m.widened.add(p.var)
            if st.in_focus:
                m.exact_shape = False
            return _WIDENED_CREDIT
        if t.th[c] == p.th:
            m.node_map[p.seed] = c
            return 1.0
        return None if hard else 0.0
    if t.kind[c] != p.kind:
        return None if hard else 0.0
    m.node_map[p.seed] = c
    kids = t.children(c)
    credit = 1.0
    strict = not st.widen
    if len(kids) == len(p.children) and (t.sh[c] == p.sh or _same_kinds(t, kids, p)):
        for pc, cc in zip(p.children, kids, strict=True):
            r = _keep(pc, cc, st, strict and hard)
            if r is None:
                return None
            credit += r
            if st.in_focus and r < pc.weight:
                m.exact_shape = False
        return credit
    if strict:
        return None if hard else 0.0
    if st.in_focus:
        m.exact_shape = False
    for i, j in _align_kinds(t, kids, p):
        r = _keep(p.children[i], kids[j], st, False)
        if r:
            credit += r
    return credit


def _same_kinds(t: FlatTree, kids: list[int], p: PNode) -> bool:
    kind = t.kind
    for pc, cc in zip(p.children, kids, strict=True):
        if pc.var >= 0:
            continue  # a hole can take anything
        if kind[cc] != pc.kind:
            return False
    return True


def _align_kinds(t: FlatTree, kids: list[int], p: PNode) -> list[tuple[int, int]]:
    """Order-preserving pairing of pattern children with candidate children."""
    pk = p.children
    n, k = len(pk), len(kids)
    if n == 0 or k == 0:
        return []
    kind, fld = t.kind, t.field
    table = [[0] * (k + 1) for _ in range(n + 1)]

    def ok(i: int, j: int) -> bool:
        return pk[i].kind == kind[kids[j]] and pk[i].field == fld[kids[j]]

    for i in range(n - 1, -1, -1):
        for j in range(k - 1, -1, -1):
            if ok(i, j):
                table[i][j] = table[i + 1][j + 1] + 1
            else:
                table[i][j] = max(table[i + 1][j], table[i][j + 1])
    out: list[tuple[int, int]] = []
    i = j = 0
    while i < n and j < k:
        if ok(i, j):
            out.append((i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def _sig(p: PNode, c: int, st: _State) -> bool:
    """Match signature node ``p`` against candidate node ``c`` exactly."""
    t = st.tree
    if t.kind[c] != p.kind:
        return False
    if p.leaf:
        if t.th[c] != p.th:
            return False
        st.m.node_map[p.seed] = c
        return True
    kids = t.children(c)
    if len(kids) != len(p.children):
        return False
    fld = t.field
    for pc, cc in zip(p.children, kids, strict=True):
        if fld[cc] != pc.field:
            return False
        if pc.role == SIG:
            if not _sig(pc, cc, st):
                return False
        else:
            r = _keep(pc, cc, st, True)
            if r is None:
                return False
            st.m.focus_credit += r
    st.m.node_map[p.seed] = c
    return True


def _after_matches(a: ANode, c: int, st: _State) -> bool:
    t = st.tree
    if a.mode == 3:
        return True
    if t.kind[c] != a.kind:
        return False
    if a.mode == 1:
        bound = st.m.bind.get(a.var)
        return bound is None or t.th[bound] == t.th[c]
    if a.mode == 2:
        return True
    if not a.children:
        return t.th[c] == a.th
    kids = t.children(c)
    if len(kids) != len(a.children):
        return False
    return all(_after_matches(ac, cc, st) for ac, cc in zip(a.children, kids, strict=True))


def _already_fixed(pat: Pattern, st: _State) -> bool:
    """Does the candidate already contain the after-side of the edit?"""
    m = st.m
    checks = pat.after_check
    if not checks:
        return False
    kids = m.kids
    if pat.mode == MODE_INSERT:
        first = checks[0]
        window = kids if len(kids) <= 40 else kids[max(0, m.lo - 4) : m.lo + 4]
        return any(_after_matches(first, c, st) for c in window)
    n = len(pat.focus)
    if len(checks) != n:
        return False
    return all(_after_matches(a, kids[m.lo + i], st) for i, a in enumerate(checks))


def _attempt(
    pat: Pattern, tree: FlatTree, parent: int, kids: list[int], lo: int, opts: MatchOptions
) -> Match | None:
    n = len(pat.focus)
    if lo < 0 or lo + n > len(kids):
        return None
    m = Match(parent, lo, kids)
    st = _State(tree, m, opts)
    fld = tree.field
    for i, p in enumerate(pat.focus):
        c = kids[lo + i]
        if fld[c] != p.field:
            return None
        if p.role == SIG:
            if not _sig(p, c, st):
                return None
        else:
            r = _keep(p, c, st, True)
            if r is None:
                return None
            m.focus_credit += r
    if st.fatal:
        return None
    st.in_focus = False
    hi = lo + n
    if pat.mode == MODE_INSERT:
        if pat.insert_pos == POS_END and lo != len(kids):
            return None
        if pat.insert_pos == POS_START and lo != 0:
            return None
    # Level 0: siblings of the focus inside the parent.
    credit = 0.0
    weight = 0.0
    for off, p in pat.siblings:
        pos = lo + off if off < 0 else hi + off - 1
        required = pat.mode == MODE_INSERT and (
            (off == -1 and pat.require_left) or (off == 1 and pat.require_right)
        )
        if not required and not opts.use_ring:
            continue
        weight += p.weight
        if pos < 0 or pos >= len(kids):
            if required:
                return None
            continue
        r = _keep(p, kids[pos], st, required)
        if r is None:
            return None
        if required and fld[kids[pos]] != p.field:
            return None
        credit += r
    if weight:
        m.level_credit.append(credit)
        m.level_weight.append(weight)
    if _already_fixed(pat, st):
        return None
    if opts.use_ring:
        node = parent
        alive = True
        for level in pat.ring:
            weight = 1.0 + sum(p.weight for _, p in level.siblings)
            credit = 0.0
            if alive:
                up = tree.parent[node]
                if up < 0 or tree.kind[up] != level.kind or fld[node] != level.field:
                    alive = False
                else:
                    credit = 1.0
                    up_kids = tree.children(up)
                    pos0 = up_kids.index(node)
                    for off, p in level.siblings:
                        pos = pos0 + off
                        if 0 <= pos < len(up_kids):
                            credit += _keep(p, up_kids[pos], st, False) or 0.0
                    node = up
            m.level_credit.append(credit)
            m.level_weight.append(weight)
    return m


def _anchor(pat: Pattern) -> tuple[int, PNode, int] | None:
    """Pick a signature node to scan for: (focus index, node, depth below root)."""
    best: tuple[int, int, PNode, int] | None = None
    for i, root in enumerate(pat.focus):
        if root.role != SIG:
            continue
        stack: list[tuple[PNode, int]] = [(root, 0)]
        while stack:
            p, depth = stack.pop()
            if p.role != SIG:
                continue
            # Prefer concrete name/literal leaves (rare), then other leaves,
            # then internal nodes; break ties towards the root.
            if p.leaf:
                rank = 0 if p.th in pat.sig_tokens else 1
            else:
                rank = 2
            if best is None or (rank, depth) < (best[0], best[3]):
                best = (rank, i, p, depth)
            for c in p.children:
                stack.append((c, depth + 1))
    if best is None:
        return None
    return best[1], best[2], best[3]


def find_matches(pat: Pattern, tree: FlatTree, opts: MatchOptions | None = None) -> list[Match]:
    """All sites in ``tree`` where ``pat`` matches."""
    opts = opts or MatchOptions()
    out: list[Match] = []
    seen: set[tuple[int, int]] = set()
    parent_of, kind = tree.parent, tree.kind
    want_parent = pat.parent_kind
    n = len(pat.focus)

    def attempt(parent: int, lo: int, kids: list[int]) -> None:
        if (parent, lo) in seen:
            return
        seen.add((parent, lo))
        m = _attempt(pat, tree, parent, kids, lo, opts)
        if m is not None:
            out.append(m)

    anchor = _anchor(pat)
    if anchor is not None:
        focus_index, node, depth = anchor
        column = tree.th if node.leaf else tree.kind
        target = node.th if node.leaf else node.kind
        pos = -1
        end = len(column)
        while len(out) < opts.max_matches:
            try:
                pos = column.index(target, pos + 1, end)
            except ValueError:
                break
            c = pos
            for _ in range(depth):
                c = parent_of[c]
                if c < 0:
                    break
            if c < 0:
                continue
            parent = parent_of[c]
            if parent < 0 or kind[parent] != want_parent:
                continue
            kids = tree.children(parent)
            attempt(parent, kids.index(c) - focus_index, kids)
        return out

    pos = -1
    end = len(kind)
    while len(out) < opts.max_matches:
        try:
            pos = kind.index(want_parent, pos + 1, end)
        except ValueError:
            break
        kids = tree.children(pos)
        if pat.mode == MODE_INSERT:
            if pat.insert_pos == POS_END:
                attempt(pos, len(kids), kids)
            elif pat.insert_pos == POS_START:
                attempt(pos, 0, kids)
            else:
                for lo in range(len(kids) + 1):
                    attempt(pos, lo, kids)
        else:
            for lo in range(len(kids) - n + 1):
                attempt(pos, lo, kids)
    return out


def match_features(pat: Pattern, tree: FlatTree, m: Match) -> dict[str, float]:
    """Similarity features of one match (all in [0, 1])."""
    focus_weight = sum(p.weight for p in pat.focus if p.role == KEEP) + sum(
        q.weight for p in pat.focus if p.role == SIG for q in _keep_roots(p)
    )
    focus_sim = m.focus_credit / focus_weight if focus_weight else 1.0
    num = den = 0.0
    for i, (credit, weight) in enumerate(zip(m.level_credit, m.level_weight, strict=True)):
        w = _LEVEL_WEIGHTS[min(i, len(_LEVEL_WEIGHTS) - 1)]
        num += w * (credit / weight if weight else 0.0)
        den += w
    ring_sim = num / den if den else 0.5
    same = same_focus = total_focus = 0
    for v in pat.vars:
        c = m.bind.get(v.index)
        hit = c is not None and tree.th[c] == v.th
        same += hit
        if v.in_focus:
            total_focus += 1
            same_focus += hit
    n_vars = len(pat.vars)
    return {
        "focus_sim": min(1.0, focus_sim),
        "ring_sim": min(1.0, ring_sim),
        "bind_same": same / n_vars if n_vars else 0.5,
        "bind_same_focus": same_focus / total_focus if total_focus else 0.5,
        "bind_cover": len(m.bind) / n_vars if n_vars else 1.0,
        "exact_shape": 1.0 if m.exact_shape else 0.0,
    }


def _keep_roots(p: PNode) -> list[PNode]:
    """Maximal kept subtrees below signature node ``p``."""
    out: list[PNode] = []
    stack = list(p.children)
    while stack:
        q = stack.pop()
        if q.role == KEEP:
            out.append(q)
        else:
            stack.extend(q.children)
    return out
