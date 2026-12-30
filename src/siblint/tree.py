"""Flat, normalized syntax trees.

tree-sitter gives a concrete syntax tree in which every bracket and comma is a
node.  siblint works on a reduced form, the :class:`FlatTree`:

* comments and other "extra" nodes are dropped;
* anonymous punctuation that adds nothing to the tree shape is dropped
  (``( ) [ ] { } , ; .``); operators and keywords are kept;
* plain string literals are collapsed into a single leaf.

Nodes are stored in pre-order in parallel lists, so a node is an ``int`` and a
subtree is the half-open index range ``[i, nxt[i])``.  Two hashes are computed
bottom-up for every node:

``th`` (text hash)
    identifies the subtree up to whitespace, comments and dropped punctuation.

``sh`` (shape hash)
    like ``th`` but with identifier and literal text abstracted away, so two
    subtrees that differ only in names and literal values share a shape hash.

Both are process-local (they involve ``hash(bytes)``) and are never persisted.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterator

from tree_sitter import Tree

from siblint.langs import CLS_IDENT, CLS_INTERNAL, CLS_LITERAL, CLS_TOKEN, Lang

__all__ = [
    "CLS_IDENT",
    "CLS_INTERNAL",
    "CLS_LITERAL",
    "CLS_TOKEN",
    "FlatTree",
    "build_tree",
    "count_errors",
    "parse",
]

_LEAF_SHAPE = 0x5EAF
_EMPTY = 0xE3B7


class FlatTree:
    """A normalized syntax tree in pre-order array form."""

    __slots__ = (
        "_line_starts",
        "cls",
        "end",
        "error_count",
        "field",
        "height",
        "kind",
        "lang",
        "nxt",
        "parent",
        "sh",
        "src",
        "start",
        "th",
        "ts",
        "ts_errors",
    )

    def __init__(self, lang: Lang, src: bytes) -> None:
        self.lang = lang
        self.src = src
        self.kind: list[int] = []
        self.start: list[int] = []
        self.end: list[int] = []
        self.parent: list[int] = []
        self.nxt: list[int] = []
        self.field: list[int] = []
        self.cls: list[int] = []
        self.th: list[int] = []
        self.sh: list[int] = []
        self.height: list[int] = []
        self.error_count = 0
        #: The tree-sitter tree this was built from; lets a small edit be
        #: re-parsed incrementally (see ``siblint.transplant``).
        self.ts: Tree | None = None
        self.ts_errors = -1  # count_errors(self.ts), computed on first use
        self._line_starts: list[int] | None = None

    # -- structure ---------------------------------------------------------

    def __len__(self) -> int:
        return len(self.kind)

    @property
    def root(self) -> int:
        return 0

    def size(self, i: int) -> int:
        """Number of nodes in the subtree rooted at ``i`` (including ``i``)."""
        return self.nxt[i] - i

    def is_leaf(self, i: int) -> bool:
        return self.nxt[i] == i + 1

    def children(self, i: int) -> list[int]:
        out: list[int] = []
        nxt = self.nxt
        c = i + 1
        stop = nxt[i]
        while c < stop:
            out.append(c)
            c = nxt[c]
        return out

    def child_index(self, i: int) -> int:
        """Position of ``i`` among its parent's children (0 for the root)."""
        p = self.parent[i]
        if p < 0:
            return 0
        nxt = self.nxt
        c = p + 1
        k = 0
        while c != i:
            c = nxt[c]
            k += 1
        return k

    def ancestors(self, i: int) -> Iterator[int]:
        p = self.parent[i]
        while p >= 0:
            yield p
            p = self.parent[p]

    def contains(self, a: int, b: int) -> bool:
        """True if ``b`` is ``a`` or a descendant of ``a``."""
        return a <= b < self.nxt[a]

    def leaves(self, i: int) -> Iterator[int]:
        nxt = self.nxt
        for j in range(i, nxt[i]):
            if nxt[j] == j + 1:
                yield j

    # -- text and positions ------------------------------------------------

    def raw(self, i: int) -> bytes:
        return self.src[self.start[i] : self.end[i]]

    def text(self, i: int) -> str:
        return self.src[self.start[i] : self.end[i]].decode("utf-8", "replace")

    def kind_name(self, i: int) -> str:
        return self.lang.kind_names[self.kind[i]]

    def field_name(self, i: int) -> str | None:
        return self.lang.field_names[self.field[i]]

    def _lines(self) -> list[int]:
        if self._line_starts is None:
            starts = [0]
            src = self.src
            pos = src.find(b"\n")
            while pos >= 0:
                starts.append(pos + 1)
                pos = src.find(b"\n", pos + 1)
            self._line_starts = starts
        return self._line_starts

    def line_of_byte(self, offset: int) -> int:
        """1-based line number containing byte ``offset``."""
        return bisect.bisect_right(self._lines(), offset)

    def line_start(self, line: int) -> int:
        """Byte offset of the start of 1-based ``line``."""
        lines = self._lines()
        if line - 1 >= len(lines):
            return len(self.src)
        return lines[line - 1]

    def line_count(self) -> int:
        return len(self._lines())

    def lines(self, i: int) -> tuple[int, int]:
        """1-based inclusive (first, last) line span of node ``i``."""
        first = self.line_of_byte(self.start[i])
        last_byte = max(self.start[i], self.end[i] - 1)
        return first, self.line_of_byte(last_byte)

    def column(self, offset: int) -> int:
        """0-based byte column of ``offset`` within its line."""
        return offset - self.line_start(self.line_of_byte(offset))

    def node_covering(self, start: int, end: int) -> int:
        """Smallest node whose byte span covers ``[start, end)``."""
        i = 0
        nxt = self.nxt
        while True:
            c = i + 1
            stop = nxt[i]
            found = -1
            while c < stop:
                if self.start[c] <= start and end <= self.end[c]:
                    found = c
                    break
                c = nxt[c]
            if found < 0:
                return i
            i = found

    # -- debugging ---------------------------------------------------------

    def sexp(self, i: int = 0, max_nodes: int = 400) -> str:
        """Compact S-expression of the subtree at ``i`` (for tests and explain)."""
        parts: list[str] = []
        budget = [max_nodes]

        def rec(n: int) -> None:
            if budget[0] <= 0:
                parts.append("...")
                return
            budget[0] -= 1
            name = self.kind_name(n)
            fname = self.field_name(n)
            prefix = f"{fname}:" if fname else ""
            if self.is_leaf(n):
                if self.cls[n] == CLS_TOKEN and not self.lang.kind_named[self.kind[n]]:
                    parts.append(f"{prefix}{self.text(n)!r}")
                else:
                    parts.append(f"{prefix}{name}{{{self.text(n)}}}")
                return
            parts.append(f"{prefix}({name}")
            for c in self.children(n):
                parts.append(" ")
                rec(c)
            parts.append(")")

        rec(i)
        return "".join(parts)


def parse(lang: Lang, src: bytes) -> FlatTree:
    """Parse ``src`` and build its :class:`FlatTree`."""
    return build_tree(lang, src, lang.parser.parse(src))


def build_tree(lang: Lang, src: bytes, ts_tree: Tree) -> FlatTree:
    """Convert a tree-sitter tree into a :class:`FlatTree`.

    The traversal is iterative (tree-sitter cursors) so that deeply nested
    input cannot overflow the Python stack.
    """
    t = FlatTree(lang, src)
    kind, start, end = t.kind, t.start, t.end
    parent, nxt, field = t.parent, t.nxt, t.field
    cls, th, sh, height = t.cls, t.th, t.sh, t.height

    canon = lang.canon
    drop = lang.drop
    leaf_cls = lang.leaf_cls
    atomic = lang.atomic
    interp = lang.interp
    n_real = lang.error_id
    errors = 0

    cursor = ts_tree.walk()
    stack: list[int] = []
    # Children hashes of the currently open nodes, kept on parallel stacks to
    # avoid re-walking children when a node closes.
    th_acc: list[list[int]] = []
    sh_acc: list[list[int]] = []
    h_acc: list[int] = []

    def close_leaf(idx: int, k: int, fid: int, has_text: bool = True) -> None:
        nxt[idx] = idx + 1
        c = leaf_cls[k] if has_text else CLS_TOKEN
        cls[idx] = c
        # A container whose children were all dropped (``()``) has no label:
        # its text is only punctuation and whitespace.
        label = hash((k, src[start[idx] : end[idx]])) if has_text else hash((k, _EMPTY))
        th[idx] = label
        shape = hash((k, _LEAF_SHAPE)) if c != CLS_TOKEN else label
        sh[idx] = shape
        height[idx] = 1
        if stack:
            th_acc[-1].append(fid)
            th_acc[-1].append(label)
            sh_acc[-1].append(fid)
            sh_acc[-1].append(shape)
            if h_acc[-1] < 1:
                h_acc[-1] = 1

    while True:
        node = cursor.node
        assert node is not None
        raw_kind = node.kind_id
        k = canon[raw_kind] if raw_kind < n_real else n_real
        if node.is_error or node.is_missing:
            errors += 1
        skip = node.is_extra or drop[k]
        if node.is_error:
            skip = False
        if not skip:
            idx = len(kind)
            fid = cursor.field_id or 0
            kind.append(k)
            start.append(node.start_byte)
            end.append(node.end_byte)
            parent.append(stack[-1] if stack else -1)
            field.append(fid)
            nxt.append(0)
            cls.append(CLS_INTERNAL)
            th.append(0)
            sh.append(0)
            height.append(0)
            is_leaf = node.child_count == 0
            if not is_leaf and atomic[k]:
                is_leaf = not any(
                    interp[canon[ch.kind_id]] if ch.kind_id < n_real else True
                    for ch in node.children
                )
            if not is_leaf and cursor.goto_first_child():
                stack.append(idx)
                th_acc.append([k])
                sh_acc.append([k])
                h_acc.append(0)
                continue
            close_leaf(idx, k, fid)
        # Advance to the next node in pre-order, closing finished parents.
        done = False
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                done = True
                break
            idx = stack.pop()
            ths = th_acc.pop()
            shs = sh_acc.pop()
            h = h_acc.pop() + 1
            nxt[idx] = len(kind)
            if len(ths) == 1:
                # Every child was dropped: the node is a leaf after all.
                close_leaf(idx, kind[idx], field[idx], has_text=False)
                continue
            tv = hash(tuple(ths))
            sv = hash(tuple(shs))
            th[idx] = tv
            sh[idx] = sv
            height[idx] = h
            if stack:
                fid = field[idx]
                th_acc[-1].append(fid)
                th_acc[-1].append(tv)
                sh_acc[-1].append(fid)
                sh_acc[-1].append(sv)
                if h_acc[-1] < h:
                    h_acc[-1] = h
        if done:
            break
    t.error_count = errors
    t.ts = ts_tree
    return t


def count_errors(ts_tree: Tree) -> int:
    """Number of ERROR and MISSING nodes in a tree-sitter tree.

    Only subtrees that tree-sitter flags as containing an error are visited,
    so a clean file costs one attribute read.
    """
    root = ts_tree.root_node
    if not root.has_error:
        return 0
    count = 0
    stack = [root]
    while stack:
        node = stack.pop()
        if node.is_error or node.is_missing:
            count += 1
        stack.extend(child for child in node.children if child.has_error or child.is_missing)
    return count
