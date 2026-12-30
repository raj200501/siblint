"""Tree differencing: a GumTree-style matcher and edit extraction.

``match_trees`` computes a mapping between the nodes of the *before* and
*after* trees of one file in three passes, following Falleri et al.,
"Fine-grained and accurate source code differencing" (ASE 2014):

1. **top-down**: identical subtrees (equal text hash) are matched greedily
   from the tallest down; ambiguous matches are resolved by how well the
   parents already agree and by relative position;
2. **bottom-up**: an unmatched container is matched to the container of the
   same kind that shares most of its already-matched descendants (Dice
   coefficient above a threshold);
3. **recovery**: inside every newly matched container pair, remaining children
   are paired by identical text, then identical shape, then by an
   order-preserving alignment of same-kind children weighted by leaf overlap.

``extract_edits`` then turns the mapping into an *edit script* whose
operations are child-range replacements: "under this matched parent pair,
children ``[b_lo, b_hi)`` of the before node became children ``[a_lo, a_hi)``
of the after node".  Leaf updates, insertions, deletions, wraps and moves all
reduce to this one operation, which is what the generalizer consumes.

``coalesce`` groups the edits of a script that are parts of one change to one
expression and gives each group the single edit that covers it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from siblint.tree import FlatTree

__all__ = ["Edit", "EditGroup", "Mapping", "coalesce", "extract_edits", "is_noop", "match_trees"]

_MIN_HEIGHT = 2  # top-down only matches subtrees with at least one child
_MIN_DICE = 0.5
_MIN_PAIR_SIM = 0.3  # recovery: minimum leaf overlap to pair two containers
_MAX_ALIGN_CELLS = 4096  # recovery: cap on the alignment DP table
_MAX_AMBIGUOUS_PAIRS = 256


class Mapping:
    """A partial one-to-one mapping between before and after nodes."""

    __slots__ = ("bwd", "fwd")

    def __init__(self, n_before: int, n_after: int) -> None:
        self.fwd = [-1] * n_before
        self.bwd = [-1] * n_after

    def link(self, b: int, a: int) -> None:
        self.fwd[b] = a
        self.bwd[a] = b

    def link_subtrees(self, t1: FlatTree, b: int, a: int) -> None:
        """Map two same-shaped subtrees node by node (parallel pre-order)."""
        fwd, bwd = self.fwd, self.bwd
        for k in range(t1.nxt[b] - b):
            fwd[b + k] = a + k
            bwd[a + k] = b + k

    def pairs(self) -> list[tuple[int, int]]:
        return [(b, a) for b, a in enumerate(self.fwd) if a >= 0]


def match_trees(t1: FlatTree, t2: FlatTree, min_dice: float = _MIN_DICE) -> Mapping:
    """Match the nodes of ``t1`` (before) and ``t2`` (after)."""
    m = Mapping(len(t1), len(t2))
    if not len(t1) or not len(t2):
        return m
    if t1.th[0] == t2.th[0] and len(t1) == len(t2):
        m.link_subtrees(t1, 0, 0)
        return m
    _top_down(t1, t2, m)
    _bottom_up(t1, t2, m, min_dice)
    return m


# -- phase 1: top-down ------------------------------------------------------


def _top_down(t1: FlatTree, t2: FlatTree, m: Mapping) -> None:
    open1: dict[int, list[int]] = {t1.height[0]: [0]}
    open2: dict[int, list[int]] = {t2.height[0]: [0]}
    ambiguous: list[tuple[list[int], list[int]]] = []

    def push_children(tree: FlatTree, table: dict[int, list[int]], node: int) -> None:
        height = tree.height
        for c in tree.children(node):
            table.setdefault(height[c], []).append(c)

    while open1 and open2:
        h1 = max(open1)
        h2 = max(open2)
        if min(h1, h2) < _MIN_HEIGHT:
            break
        if h1 > h2:
            for n in open1.pop(h1):
                push_children(t1, open1, n)
            continue
        if h2 > h1:
            for n in open2.pop(h2):
                push_children(t2, open2, n)
            continue
        level1 = open1.pop(h1)
        level2 = open2.pop(h2)
        by1: dict[int, list[int]] = {}
        for n in level1:
            by1.setdefault(t1.th[n], []).append(n)
        by2: dict[int, list[int]] = {}
        for n in level2:
            by2.setdefault(t2.th[n], []).append(n)
        for h, n1s in by1.items():
            n2s = by2.get(h)
            if n2s is None:
                for n in n1s:
                    push_children(t1, open1, n)
            elif len(n1s) == 1 and len(n2s) == 1:
                if t1.size(n1s[0]) == t2.size(n2s[0]):
                    m.link_subtrees(t1, n1s[0], n2s[0])
            else:
                ambiguous.append((n1s, n2s))
        for h, n2s in by2.items():
            if h not in by1:
                for n in n2s:
                    push_children(t2, open2, n)

    for n1s, n2s in ambiguous:
        _resolve_ambiguous(t1, t2, m, n1s, n2s)


def _resolve_ambiguous(
    t1: FlatTree, t2: FlatTree, m: Mapping, n1s: list[int], n2s: list[int]
) -> None:
    """Pair up identical subtrees that occur several times on either side."""
    n1s = sorted(n1s)
    n2s = sorted(n2s)
    if len(n1s) * len(n2s) > _MAX_AMBIGUOUS_PAIRS:
        # Too many copies to score pairwise: keep document order.
        for b, a in zip(n1s, n2s, strict=False):
            if t1.size(b) == t2.size(a):
                m.link_subtrees(t1, b, a)
        return
    # Prefer the pair whose parents already share the most matched nodes, then
    # the pair that sits at the same child position, then the nearest in
    # document order.  (Ranks within the two candidate lists are not comparable
    # when one side has more copies than the other.)
    scored: list[tuple[float, int, int, int, int]] = []
    idx1 = {b: t1.child_index(b) for b in n1s}
    idx2 = {a: t2.child_index(a) for a in n2s}
    for b in n1s:
        for a in n2s:
            sim = _dice(t1, t2, m, t1.parent[b], t2.parent[a])
            scored.append((-sim, abs(idx1[b] - idx2[a]), abs(b - a), b, a))
    scored.sort()
    used1: set[int] = set()
    used2: set[int] = set()
    for _, _, _, b, a in scored:
        if b in used1 or a in used2:
            continue
        used1.add(b)
        used2.add(a)
        if t1.size(b) == t2.size(a):
            m.link_subtrees(t1, b, a)


def _dice(t1: FlatTree, t2: FlatTree, m: Mapping, b: int, a: int) -> float:
    """Dice coefficient of two containers over their matched descendants."""
    if b < 0 or a < 0:
        return 0.0
    lo, hi = a, t2.nxt[a]
    fwd = m.fwd
    common = 0
    for d in range(b + 1, t1.nxt[b]):
        if lo < fwd[d] < hi:
            common += 1
    total = (t1.nxt[b] - b - 1) + (hi - lo - 1)
    return 2.0 * common / total if total else 0.0


# -- phase 2: bottom-up -----------------------------------------------------


def _bottom_up(t1: FlatTree, t2: FlatTree, m: Mapping, min_dice: float) -> None:
    fwd, bwd = m.fwd, m.bwd
    kind1, kind2 = t1.kind, t2.kind
    parent2 = t2.parent
    # Descending pre-order index visits every descendant before its ancestors.
    for b in range(len(t1) - 1, 0, -1):
        if fwd[b] >= 0 or t1.is_leaf(b):
            continue
        want = kind1[b]
        seen: set[int] = set()
        candidates: list[int] = []
        for d in range(b + 1, t1.nxt[b]):
            a = fwd[d]
            if a < 0:
                continue
            p = parent2[a]
            while p > 0 and p not in seen:
                seen.add(p)
                if bwd[p] < 0 and kind2[p] == want:
                    candidates.append(p)
                p = parent2[p]
        best = -1
        best_sim = 0.0
        for a in candidates:
            sim = _dice(t1, t2, m, b, a)
            if sim > best_sim or (sim == best_sim and best >= 0 and a < best):
                best, best_sim = a, sim
        if best >= 0 and best_sim >= min_dice:
            m.link(b, best)
            _recover(t1, t2, m, b, best)
    if fwd[0] < 0 and bwd[0] < 0 and kind1[0] == kind2[0]:
        m.link(0, 0)
    if fwd[0] == 0:
        _recover(t1, t2, m, 0, 0)


# -- phase 3: recovery ------------------------------------------------------


def _recover(t1: FlatTree, t2: FlatTree, m: Mapping, b: int, a: int) -> None:
    """Match the still-unmatched children of the matched pair ``(b, a)``."""
    stack = [(b, a)]
    fwd, bwd = m.fwd, m.bwd
    while stack:
        pb, pa = stack.pop()
        u1 = [c for c in t1.children(pb) if fwd[c] < 0]
        u2 = [c for c in t2.children(pa) if bwd[c] < 0]
        if not u1 or not u2:
            continue
        # 1. identical subtrees, order-preserving, then any leftover identical
        #    pairs regardless of order (reordered siblings).
        for i, j in _lcs(u1, u2, t1.th, t2.th):
            if t1.size(u1[i]) == t2.size(u2[j]):
                m.link_subtrees(t1, u1[i], u2[j])
        u1 = [c for c in u1 if fwd[c] < 0]
        u2 = [c for c in u2 if bwd[c] < 0]
        if u1 and u2:
            pool: dict[int, list[int]] = {}
            for c in u2:
                pool.setdefault(t2.th[c], []).append(c)
            for c in u1:
                twins = pool.get(t1.th[c])
                if twins:
                    other = twins.pop(0)
                    if t1.size(c) == t2.size(other):
                        m.link_subtrees(t1, c, other)
            u1 = [c for c in u1 if fwd[c] < 0]
            u2 = [c for c in u2 if bwd[c] < 0]
        if not u1 or not u2:
            continue
        # 2. same shape (only names and literals differ).  The roots are
        #    linked and their children recovered recursively rather than
        #    linked position by position, so that reordered operands inside a
        #    same-shaped statement are still found by step 1.
        for i, j in _lcs(u1, u2, t1.sh, t2.sh):
            m.link(u1[i], u2[j])
            stack.append((u1[i], u2[j]))
        u1 = [c for c in u1 if fwd[c] < 0]
        u2 = [c for c in u2 if bwd[c] < 0]
        if not u1 or not u2:
            continue
        # 3. same kind, aligned in order, weighted by shared leaves.
        for i, j in _align(t1, t2, u1, u2):
            m.link(u1[i], u2[j])
            stack.append((u1[i], u2[j]))


def _lcs(u1: list[int], u2: list[int], key1: list[int], key2: list[int]) -> list[tuple[int, int]]:
    """Longest common subsequence of two node lists under hash equality."""
    n, k = len(u1), len(u2)
    if n == 1 and k == 1:
        return [(0, 0)] if key1[u1[0]] == key2[u2[0]] else []
    table = [[0] * (k + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        row = table[i]
        below = table[i + 1]
        h = key1[u1[i]]
        for j in range(k - 1, -1, -1):
            if h == key2[u2[j]]:
                row[j] = below[j + 1] + 1
            else:
                row[j] = below[j] if below[j] >= row[j + 1] else row[j + 1]
    out: list[tuple[int, int]] = []
    i = j = 0
    while i < n and j < k:
        if key1[u1[i]] == key2[u2[j]]:
            out.append((i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def _leaf_bag(t: FlatTree, n: int) -> dict[int, int]:
    bag: dict[int, int] = {}
    th, nxt = t.th, t.nxt
    for j in range(n, nxt[n]):
        if nxt[j] == j + 1:
            bag[th[j]] = bag.get(th[j], 0) + 1
    return bag


def _pair_sim(t1: FlatTree, t2: FlatTree, b: int, a: int) -> float:
    """Similarity of two same-kind nodes in [0, 1]; 0 means "do not pair"."""
    leaf1, leaf2 = t1.is_leaf(b), t2.is_leaf(a)
    if leaf1 and leaf2:
        return 0.5  # an updated token
    bag1 = _leaf_bag(t1, b)
    bag2 = _leaf_bag(t2, a)
    common = 0
    for h, c in bag1.items():
        other = bag2.get(h)
        if other:
            common += c if c < other else other
    total = sum(bag1.values()) + sum(bag2.values())
    sim = 2.0 * common / total if total else 0.0
    return sim if sim >= _MIN_PAIR_SIM else 0.0


def _align(t1: FlatTree, t2: FlatTree, u1: list[int], u2: list[int]) -> list[tuple[int, int]]:
    """Order-preserving alignment of same-kind nodes maximizing similarity."""
    n, k = len(u1), len(u2)
    if n * k > _MAX_ALIGN_CELLS:
        # Too large for the weighted alignment: fall back to kinds only.
        return _lcs(u1, u2, t1.kind, t2.kind)
    sims = [[0.0] * k for _ in range(n)]
    for i in range(n):
        ki = t1.kind[u1[i]]
        for j in range(k):
            if ki == t2.kind[u2[j]]:
                sims[i][j] = _pair_sim(t1, t2, u1[i], u2[j])
    table = [[0.0] * (k + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(k - 1, -1, -1):
            best = table[i + 1][j] if table[i + 1][j] >= table[i][j + 1] else table[i][j + 1]
            s = sims[i][j]
            if s > 0.0 and table[i + 1][j + 1] + s > best:
                best = table[i + 1][j + 1] + s
            table[i][j] = best
    out: list[tuple[int, int]] = []
    i = j = 0
    while i < n and j < k:
        s = sims[i][j]
        if s > 0.0 and table[i][j] == table[i + 1][j + 1] + s:
            out.append((i, j))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


# -- edit script ------------------------------------------------------------


@dataclass(frozen=True)
class Edit:
    """Children ``b_nodes`` of ``parent_b`` were replaced by ``a_nodes`` of ``parent_a``.

    ``b_lo``/``a_lo`` are the child positions where the ranges start, so an
    insertion (empty ``b_nodes``) still knows where it happened.  ``parent_b``
    and ``parent_a`` are matched to each other, or both ``-1`` when the whole
    file changed kind.
    """

    parent_b: int
    parent_a: int
    b_lo: int
    a_lo: int
    b_nodes: tuple[int, ...]
    a_nodes: tuple[int, ...]

    @property
    def is_insert(self) -> bool:
        return not self.b_nodes

    @property
    def is_delete(self) -> bool:
        return not self.a_nodes


def extract_edits(t1: FlatTree, t2: FlatTree, m: Mapping) -> list[Edit]:
    """Derive the edit script (child-range replacements) from a mapping."""
    edits: list[Edit] = []
    if not len(t1) or not len(t2):
        return edits
    if m.fwd[0] != 0:
        return [Edit(-1, -1, 0, 0, (0,), (0,))]
    fwd = m.fwd
    stack: list[tuple[int, int]] = [(0, 0)]
    while stack:
        b, a = stack.pop()
        if t1.th[b] == t2.th[a]:
            continue
        cb = t1.children(b)
        ca = t2.children(a)
        if not cb or not ca:
            # A changed leaf, or a container that became empty/non-empty: the
            # pair itself is the unit that changed inside its parent.
            pb, pa = t1.parent[b], t2.parent[a]
            if pb < 0 or pa < 0:
                edits.append(Edit(-1, -1, 0, 0, (0,), (0,)))
            else:
                edits.append(Edit(pb, pa, t1.child_index(b), t2.child_index(a), (b,), (a,)))
            continue
        pos_a = {node: idx for idx, node in enumerate(ca)}
        linked: list[tuple[int, int]] = []
        for i, x in enumerate(cb):
            y = fwd[x]
            if y >= 0:
                j = pos_a.get(y, -1)
                if j >= 0:
                    linked.append((i, j))
        aligned = _increasing(linked)
        moved = len(aligned) != len(linked)
        gaps: list[tuple[int, int, int, int]] = []
        prev_i = prev_j = -1
        for i, j in [*aligned, (len(cb), len(ca))]:
            if i - prev_i > 1 or j - prev_j > 1:
                gaps.append((prev_i + 1, i, prev_j + 1, j))
            prev_i, prev_j = i, j
        if moved and gaps:
            # Reordered children: one edit spanning every gap, so that a moved
            # child is seen leaving and arriving in the same operation.
            b_lo, a_lo = gaps[0][0], gaps[0][2]
            b_hi, a_hi = gaps[-1][1], gaps[-1][3]
            gaps = [(b_lo, b_hi, a_lo, a_hi)]
        for b_lo, b_hi, a_lo, a_hi in gaps:
            edits.append(Edit(b, a, b_lo, a_lo, tuple(cb[b_lo:b_hi]), tuple(ca[a_lo:a_hi])))
        for i, j in aligned:
            if any(g[0] <= i < g[1] for g in gaps):
                continue  # absorbed by a merged gap
            if t1.th[cb[i]] != t2.th[ca[j]]:
                stack.append((cb[i], ca[j]))
    edits.sort(key=lambda e: t1.start[e.b_nodes[0]] if e.b_nodes else _insert_offset(t1, e))
    return edits


def is_noop(t1: FlatTree, t2: FlatTree, e: Edit) -> bool:
    """True if ``e`` replaces nodes by nodes with the same text.

    The mapping is one-to-one, so of two identical subtrees on one side only
    one can be matched to their single counterpart on the other.  When the
    parents are then paired the other way round, the script reports the
    unmatched twin as replaced by an identical node.
    """
    return [t1.th[n] for n in e.b_nodes] == [t2.th[n] for n in e.a_nodes]


def _insert_offset(t1: FlatTree, e: Edit) -> int:
    kids = t1.children(e.parent_b) if e.parent_b >= 0 else []
    if e.b_lo < len(kids):
        return t1.start[kids[e.b_lo]]
    return t1.end[e.parent_b] if e.parent_b >= 0 else 0


def _increasing(pairs: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Longest subsequence of ``pairs`` (sorted by first) increasing in second."""
    n = len(pairs)
    if n <= 1:
        return list(pairs)
    best = [1] * n
    prev = [-1] * n
    for i in range(n):
        ji = pairs[i][1]
        for k in range(i):
            if pairs[k][1] < ji and best[k] + 1 > best[i]:
                best[i] = best[k] + 1
                prev[i] = k
    end = max(range(n), key=lambda i: (best[i], -i))
    out: list[tuple[int, int]] = []
    while end >= 0:
        out.append(pairs[end])
        end = prev[end]
    out.reverse()
    return out


# -- coalescing ---------------------------------------------------------------

# Node kinds that hold a sequence of statements, members or cases.  Two edits
# on different sides of such a node belong to different statements.
_SEQUENCE_KIND = re.compile(
    r"block|body|suite|_case$|^switch_default$"
    r"|^(module|program|source_file|translation_unit)$"
    r"|declaration_list$|variant_list$"
)
_MAX_STEPS = 2  # tree distance between the parents of two parts of one edit
_COALESCE_WINDOW = 8  # only edits this close in document order are compared
_MAX_MERGED_NODES = 120


@dataclass(frozen=True)
class EditGroup:
    """One logical edit.

    ``parts`` is empty when the group is a single edit of the script.
    Otherwise ``edit`` was assembled from the edits in ``parts`` and replaces
    the smallest range of sibling nodes that contains all of them.
    """

    edit: Edit
    parts: tuple[Edit, ...] = ()


def coalesce(t1: FlatTree, t2: FlatTree, edits: Sequence[Edit]) -> list[EditGroup]:
    """Group the edits that are parts of one change to one expression.

    The edit script is as fine-grained as the mapping allows: rewriting
    ``round(x, 2)`` to ``money(x)`` yields "replace the callee" and "delete the
    second argument".  Generalized separately, each half matches code the
    other half would not, and transplants half of the change.

    Two edits are parts of one change when their parents are at most two tree
    steps apart, no statement sequence lies between them, and the children of
    their common ancestor that they touch are adjacent: an unchanged child
    between two edits (the operator of ``a + b``, the ``=`` of an assignment,
    an untouched argument) keeps them apart.  Groups are the connected
    components of that relation.
    """
    count = len(edits)
    if count < 2:
        return [EditGroup(e) for e in edits]
    sequence = _SequenceKinds(t1)
    leader = list(range(count))

    def find(i: int) -> int:
        while leader[i] != i:
            leader[i] = leader[leader[i]]
            i = leader[i]
        return i

    for i in range(count):
        for j in range(i + 1, min(count, i + 1 + _COALESCE_WINDOW)):
            if _are_parts(t1, edits[i], edits[j], sequence):
                leader[find(j)] = find(i)
    members: dict[int, list[int]] = {}
    for i in range(count):
        members.setdefault(find(i), []).append(i)
    out: list[EditGroup] = []
    for i in range(count):
        group = members.get(i)
        if group is None:
            continue  # emitted with the first edit of its group
        merged = _merge(t1, t2, [edits[k] for k in group]) if len(group) > 1 else None
        if merged is None:
            out.extend(EditGroup(edits[k]) for k in group)
        else:
            out.append(EditGroup(merged, tuple(edits[k] for k in group)))
    return out


class _SequenceKinds:
    def __init__(self, tree: FlatTree) -> None:
        self.tree = tree
        self.cache: dict[int, bool] = {}

    def __call__(self, node: int) -> bool:
        kind = self.tree.kind[node]
        known = self.cache.get(kind)
        if known is None:
            known = bool(_SEQUENCE_KIND.search(self.tree.kind_name(node)))
            self.cache[kind] = known
        return known


def _are_parts(t1: FlatTree, x: Edit, y: Edit, sequence: _SequenceKinds) -> bool:
    if x.parent_b < 0 or y.parent_b < 0:
        return False
    chain_x = _chain(t1, x.parent_b)
    chain_y = _chain(t1, y.parent_b)
    for steps in range(_MAX_STEPS + 1):
        for dx in range(steps + 1):
            dy = steps - dx
            if dx < len(chain_x) and dy < len(chain_y) and chain_x[dx] == chain_y[dy]:
                if any(sequence(n) for n in (*chain_x[: dx + 1], *chain_y[:dy])):
                    return False
                top = chain_x[dx]
                lo_x, hi_x = _touched(t1, top, x, chain_x, dx)
                lo_y, hi_y = _touched(t1, top, y, chain_y, dy)
                return max(lo_x, lo_y) <= min(hi_x, hi_y)
    return False


def _chain(tree: FlatTree, node: int) -> list[int]:
    """``node`` and up to ``_MAX_STEPS`` of its ancestors, nearest first."""
    out = [node]
    while len(out) <= _MAX_STEPS and tree.parent[out[-1]] >= 0:
        out.append(tree.parent[out[-1]])
    return out


def _touched(tree: FlatTree, top: int, e: Edit, chain: list[int], steps: int) -> tuple[int, int]:
    """Half-open range of the children of ``top`` that ``e`` changes or lies in."""
    if steps == 0:
        return e.b_lo, e.b_lo + len(e.b_nodes)
    at = tree.child_index(chain[steps - 1])
    return at, at + 1


def _merge(t1: FlatTree, t2: FlatTree, parts: list[Edit]) -> Edit | None:
    """The single edit that replaces everything ``parts`` touch, or None if too large."""
    top = parts[0].parent_b
    for e in parts[1:]:
        top = _common_ancestor(t1, top, e.parent_b)
    b_lo = b_hi = a_lo = a_hi = -1
    top_a = -1
    for e in parts:
        node_b, node_a = e.parent_b, e.parent_a
        lo_b, hi_b = e.b_lo, e.b_lo + len(e.b_nodes)
        lo_a, hi_a = e.a_lo, e.a_lo + len(e.a_nodes)
        # Parents are matched pairs all the way up, so the same number of
        # steps on the after side reaches the node matched to ``top``.
        while node_b != top:
            lo_b = t1.child_index(node_b)
            lo_a = t2.child_index(node_a)
            hi_b, hi_a = lo_b + 1, lo_a + 1
            node_b, node_a = t1.parent[node_b], t2.parent[node_a]
            if node_b < 0 or node_a < 0:
                return None
        if top_a not in (-1, node_a):
            return None
        top_a = node_a
        b_lo = lo_b if b_lo < 0 else min(b_lo, lo_b)
        a_lo = lo_a if a_lo < 0 else min(a_lo, lo_a)
        b_hi, a_hi = max(b_hi, hi_b), max(a_hi, hi_a)
    b_nodes = tuple(t1.children(top)[b_lo:b_hi])
    a_nodes = tuple(t2.children(top_a)[a_lo:a_hi])
    if sum(t1.size(n) for n in b_nodes) > _MAX_MERGED_NODES:
        return None
    if sum(t2.size(n) for n in a_nodes) > _MAX_MERGED_NODES:
        return None
    return Edit(top, top_a, b_lo, a_lo, b_nodes, a_nodes)


def _common_ancestor(tree: FlatTree, x: int, y: int) -> int:
    # Pre-order numbering: an ancestor has a smaller index than its descendants
    # and its subtree is the index range [node, nxt[node]).
    while not (x <= y < tree.nxt[x]):
        x = tree.parent[x]
    return x
