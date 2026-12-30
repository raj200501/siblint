from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from helpers import edits, tree
from siblint.treediff import extract_edits, match_trees
from test_tree import FUNCTIONS


def _texts(t, nodes):  # type: ignore[no-untyped-def]
    return [t.text(n) for n in nodes]


def test_identical_trees_have_no_edits() -> None:
    src = "def f(a):\n    return a + 1\n"
    _, _, es = edits("python", src, src.replace("a + 1", "a  +  1  # same"))
    assert es == []


CASES = [
    ("python", "x = buf[:n]\n", "x = buf[:n + 1]\n", ["n"], ["n + 1"]),
    ("python", "y = foo.bar\n", "y = foo.baz\n", ["bar"], ["baz"]),
    ("python", "if a < b:\n    pass\n", "if a <= b:\n    pass\n", ["<"], ["<="]),
    ("python", "f(a)\n", "f(a, key=1)\n", [], ["key=1"]),
    ("python", "f(a, b)\n", "f(a)\n", ["b"], []),
    ("python", "f(a, b)\n", "f(b, a)\n", ["a", "b"], ["b", "a"]),
    (
        "javascript",
        "const r = get(1);\n",
        "const r = await get(1);\n",
        ["get(1)"],
        ["await get(1)"],
    ),
    ("go", "package p\nfunc f() { g(1) }\n", "package p\nfunc f() { g(2) }\n", ["1"], ["2"]),
    ("rust", "fn f() { a.len() - 1; }\n", "fn f() { a.len().saturating_sub(1); }\n", None, None),
]


@pytest.mark.parametrize(("lang", "before", "after", "removed", "added"), CASES)
def test_minimal_edit(lang, before, after, removed, added) -> None:  # type: ignore[no-untyped-def]
    t1, t2, es = edits(lang, before, after)
    assert len(es) == 1
    e = es[0]
    if removed is not None:
        assert _texts(t1, e.b_nodes) == removed
        assert _texts(t2, e.a_nodes) == added
    assert e.is_insert == (not e.b_nodes)
    assert e.is_delete == (not e.a_nodes)


def test_statement_insertion_and_deletion() -> None:
    before = "def f(x):\n    y = g(x)\n    return y\n"
    after = "def f(x):\n    if x is None:\n        return None\n    y = g(x)\n    return y\n"
    _, t2, es = edits("python", before, after)
    assert len(es) == 1
    assert es[0].is_insert
    assert t2.text(es[0].a_nodes[0]).startswith("if x is None")
    _, _, back = edits("python", after, before)
    assert len(back) == 1
    assert back[0].is_delete


def test_two_sites_give_two_edits() -> None:
    before = "def f(a):\n    return a[:n]\n\ndef g(b):\n    return b[:m]\n"
    after = "def f(a):\n    return a[:n + 1]\n\ndef g(b):\n    return b[:m + 1]\n"
    _, _, es = edits("python", before, after)
    assert len(es) == 2


def _check_mapping(t1, t2, m) -> None:  # type: ignore[no-untyped-def]
    seen = set()
    for a, b in enumerate(m.fwd):
        if b < 0:
            continue
        assert m.bwd[b] == a
        assert b not in seen
        seen.add(b)
        assert t1.kind[a] == t2.kind[b]
        pa, pb = t1.parent[a], t2.parent[b]
        if pa >= 0 and pb >= 0 and m.fwd[pa] >= 0 and t1.th[a] == t2.th[b]:
            # identical subtrees under mapped parents keep their descendants mapped
            assert m.fwd[a] == b
    assert m.fwd[0] == 0


def _check_edits(t1, t2, m, es) -> None:  # type: ignore[no-untyped-def]
    for e in es:
        assert m.fwd[e.parent_b] == e.parent_a
        kb, ka = t1.children(e.parent_b), t2.children(e.parent_a)
        assert list(e.b_nodes) == kb[e.b_lo : e.b_lo + len(e.b_nodes)]
        assert list(e.a_nodes) == ka[e.a_lo : e.a_lo + len(e.a_nodes)]
        assert e.b_nodes or e.a_nodes
    # every node outside the edited ranges is mapped to a node with equal label
    edited = set()
    for e in es:
        for n in e.b_nodes:
            edited.update(range(n, t1.nxt[n]))
    for i in range(len(t1)):
        if i not in edited:
            assert m.fwd[i] >= 0, t1.text(i)
            if t1.is_leaf(i):
                assert t1.th[i] == t2.th[m.fwd[i]]


@settings(max_examples=120, deadline=None)
@given(FUNCTIONS, FUNCTIONS)
def test_mapping_and_edit_script_are_well_formed(a: str, b: str) -> None:
    t1, t2 = tree("python", a), tree("python", b)
    m = match_trees(t1, t2)
    _check_mapping(t1, t2, m)
    es = extract_edits(t1, t2, m)
    _check_edits(t1, t2, m, es)
    assert (not es) == (t1.th[0] == t2.th[0])


@settings(max_examples=120, deadline=None)
@given(FUNCTIONS, st.data())
def test_single_token_mutation_yields_one_local_edit(src: str, data: st.DataObject) -> None:
    t1 = tree("python", src)
    leaves = [i for i in range(len(t1)) if t1.is_leaf(i) and t1.text(i) in "abcxy"]
    if not leaves:
        return
    victim = data.draw(st.sampled_from(leaves))
    mutated = src.encode()[: t1.start[victim]] + b"zz" + src.encode()[t1.end[victim] :]
    t2 = tree("python", mutated.decode())
    m = match_trees(t1, t2)
    es = extract_edits(t1, t2, m)
    _check_edits(t1, t2, m, es)
    assert len(es) == 1
    assert [t2.text(n) for n in es[0].a_nodes] == ["zz"]
    assert list(es[0].b_nodes) == [victim]
