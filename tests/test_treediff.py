from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from helpers import edits, tree
from siblint.treediff import coalesce, extract_edits, is_noop, match_trees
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


def test_replacing_a_node_by_its_twin_is_recognized_as_a_noop() -> None:
    # The parameter list of the deleted function is the one matched to the
    # surviving list, so in the pair of functions that stays the two lists are
    # not linked, and the script replaces "(a, b)" by "(a, b)".
    before = "def a_0(a, b):\n    return a\n\ndef a_1(a, b):\n    a = b\n"
    after = "def a_0(a, b):\n    a = a\n"
    t1, t2, es = edits("python", before, after)
    noops = [e for e in es if is_noop(t1, t2, e)]
    assert [_texts(t1, e.b_nodes) for e in noops] == [["(a, b)"]]
    assert [_texts(t2, e.a_nodes) for e in noops] == [["(a, b)"]]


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


# -- coalescing ----------------------------------------------------------------


def _groups(lang: str, before: str, after: str):  # type: ignore[no-untyped-def]
    t1, t2, es = edits(lang, before, after)
    return t1, t2, es, coalesce(t1, t2, es)


def test_callee_and_argument_edits_are_one_logical_edit() -> None:
    before = "def tax(o):\n    return round(o.subtotal * RATE, 2)\n"
    after = "def tax(o):\n    return money(o.subtotal * RATE)\n"
    t1, t2, es, groups = _groups("python", before, after)
    assert sorted(_texts(t1, e.b_nodes) for e in es) == [["2"], ["round"]]
    assert len(groups) == 1
    whole = groups[0].edit
    assert _texts(t1, whole.b_nodes) == ["round", "(o.subtotal * RATE, 2)"]
    assert _texts(t2, whole.a_nodes) == ["money", "(o.subtotal * RATE)"]
    assert t1.kind_name(whole.parent_b) == t2.kind_name(whole.parent_a) == "call"
    assert sorted(_texts(t1, e.b_nodes) for e in groups[0].parts) == [["2"], ["round"]]


@pytest.mark.parametrize(
    ("lang", "before", "after", "removed", "added"),
    [
        (
            "python",
            "y = self.round(x, 2)\n",
            "y = self.money(x)\n",
            ["self.round", "(x, 2)"],
            ["self.money", "(x)"],
        ),
        (
            "typescript",
            "const y = obj.load(key, false);\n",
            "const y = obj.loadSync(key);\n",
            ["obj.load", "(key, false)"],
            ["obj.loadSync", "(key)"],
        ),
        (
            "go",
            "package p\nfunc f() { x := conv.Atoi(s, 10) }\n",
            "package p\nfunc f() { x := conv.ParseInt(s) }\n",
            ["conv.Atoi", "(s, 10)"],
            ["conv.ParseInt", "(s)"],
        ),
        (
            "rust",
            "fn f() { let n = parse(s, 10); }\n",
            "fn f() { let n = parse_int(s); }\n",
            ["parse", "(s, 10)"],
            ["parse_int", "(s)"],
        ),
        (
            "python",
            "f(x, timeout=5)\n",
            "f(x, timeout=10, retries=3)\n",
            ["timeout=5"],
            ["timeout=10", "retries=3"],
        ),
    ],
)
def test_adjacent_parts_of_one_expression_coalesce(lang, before, after, removed, added) -> None:  # type: ignore[no-untyped-def]
    t1, t2, es, groups = _groups(lang, before, after)
    assert len(es) == 2
    assert len(groups) == 1
    assert _texts(t1, groups[0].edit.b_nodes) == removed
    assert _texts(t2, groups[0].edit.a_nodes) == added
    assert len(groups[0].parts) == 2


@pytest.mark.parametrize(
    ("lang", "before", "after", "count"),
    [
        # Two statements that received the same edit.
        ("python", "x = g(a)\ny = g(b)\n", "x = g(a, True)\ny = g(b, True)\n", 2),
        # A signature and the body below it.
        (
            "python",
            "def f(o) -> float:\n    return o.x\n",
            "def f(o) -> Decimal:\n    return o.y\n",
            2,
        ),
        # A condition and the block it guards.
        ("python", "if a < b:\n    f(a)\n", "if a <= b:\n    g(a)\n", 2),
        ("python", "if a:\n    f(a)\n", "if b:\n    f(a)\n    g(a)\n", 2),
        # Two renames in the operands of one expression: an unchanged operator between.
        ("python", "t = a.foo(x) + b.bar(y)\n", "t = a.foo2(x) + b.bar2(y)\n", 2),
        ("python", "x = f(a)\n", "y = g(a)\n", 2),
        # Entries of a collection that stay apart.
        ("python", "d = {'a': 1, 'b': 2, 'c': 3}\n", "d = {'a': 10, 'b': 2, 'c': 30}\n", 2),
        ("javascript", "f(a, b, c);\n", "f(a2, b, c2);\n", 2),
        (
            "javascript",
            "switch (x) { case 1: f(); break; case 2: g(); }\n",
            "switch (x) { case 1: f2(); break; case 2: g2(); }\n",
            2,
        ),
    ],
)
def test_independent_edits_stay_apart(lang: str, before: str, after: str, count: int) -> None:
    _, _, es, groups = _groups(lang, before, after)
    assert len(es) == count
    assert [g.edit for g in groups] == es
    assert all(not g.parts for g in groups)


def test_a_chain_of_touching_edits_is_one_group() -> None:
    t1, t2, es, groups = _groups("python", "r = f(a, g(b), c)\n", "r = f(a2, g(b2), c2)\n")
    assert len(es) == 3
    assert len(groups) == 1
    assert _texts(t1, groups[0].edit.b_nodes) == ["a", "g(b)", "c"]
    assert _texts(t2, groups[0].edit.a_nodes) == ["a2", "g(b2)", "c2"]


def _check_groups(t1, t2, es, groups) -> None:  # type: ignore[no-untyped-def]
    """Every edit is in exactly one group, and a merged edit covers its parts."""
    seen = []
    for g in groups:
        if not g.parts:
            seen.append(g.edit)
            continue
        assert len(g.parts) >= 2
        seen.extend(g.parts)
        whole = g.edit
        assert t1.kind[whole.parent_b] == t2.kind[whole.parent_a]
        kids_b, kids_a = t1.children(whole.parent_b), t2.children(whole.parent_a)
        assert tuple(kids_b[whole.b_lo : whole.b_lo + len(whole.b_nodes)]) == whole.b_nodes
        assert tuple(kids_a[whole.a_lo : whole.a_lo + len(whole.a_nodes)]) == whole.a_nodes
        b_lo = t1.start[whole.b_nodes[0]] if whole.b_nodes else 0
        b_hi = t1.end[whole.b_nodes[-1]] if whole.b_nodes else len(t1.src)
        for part in g.parts:
            for n in part.b_nodes:
                assert b_lo <= t1.start[n]
                assert t1.end[n] <= b_hi
        # The children outside the merged ranges pair up, in order.  An edit
        # that is not a part of this group can change other children of the
        # same parent (an unchanged child between them keeps it apart), so the
        # children such an edit touches are left out of the comparison.
        others_b = {
            n for e in es if e not in g.parts and e.parent_b == whole.parent_b for n in e.b_nodes
        }
        others_a = {
            n for e in es if e not in g.parts and e.parent_a == whole.parent_a for n in e.a_nodes
        }
        outside_b = [
            t1.kind[k]
            for i, k in enumerate(kids_b)
            if not whole.b_lo <= i < whole.b_lo + len(whole.b_nodes) and k not in others_b
        ]
        outside_a = [
            t2.kind[k]
            for j, k in enumerate(kids_a)
            if not whole.a_lo <= j < whole.a_lo + len(whole.a_nodes) and k not in others_a
        ]
        assert outside_b == outside_a
    assert sorted(map(repr, seen)) == sorted(map(repr, es))


def test_a_separate_edit_under_the_parent_of_a_merged_one_stays_separate() -> None:
    """A case the property test below found, against its own invariant.

    The after-side does not parse, and the tree diff pairs the second function
    of the before-side with the first of the after-side.  Name and parameters
    merge into one edit; the body is an edit of its own under the same parent,
    apart from them because the colon between is unchanged, and it replaces
    one child by two.  The invariant used to compare all children outside the
    merged range and so counted the body edit against the merged one.
    """
    before = (
        "def a_0(a, b):\n    if a():\n        a = a\n    a = a\n    a = a\n    return a\n\n"
        "def a_1(a, b):\n    a = a\n    if a:\n        a = a\n\n"
    )
    after = before.replace("    if a():", "    if_x a():")
    t1, t2, es, groups = _groups("python", before, after)
    merged = [g for g in groups if g.parts]
    assert len(merged) == 1
    whole = merged[0].edit
    assert _texts(t1, whole.b_nodes) == ["a_1", "(a, b)"]
    assert _texts(t2, whole.a_nodes) == ["a_0", "(a, b)"]
    body = [g.edit for g in groups if not g.parts and g.edit.parent_b == whole.parent_b]
    assert len(body) == 1
    assert (len(body[0].b_nodes), len(body[0].a_nodes)) == (1, 2)
    _check_groups(t1, t2, es, groups)


@settings(max_examples=150, deadline=None)
@given(FUNCTIONS, FUNCTIONS)
def test_coalescing_partitions_the_edit_script(a: str, b: str) -> None:
    t1, t2, es, groups = _groups("python", a, b)
    _check_groups(t1, t2, es, groups)


@settings(max_examples=150, deadline=None)
@given(FUNCTIONS, st.data())
def test_coalescing_after_two_token_mutations(src: str, data: st.DataObject) -> None:
    tokens = src.split(" ")
    picks = data.draw(st.lists(st.integers(0, len(tokens) - 1), min_size=2, max_size=3))
    for i in picks:
        if tokens[i].isidentifier():
            tokens[i] = tokens[i] + "_x"
    t1, t2, es, groups = _groups("python", src, " ".join(tokens))
    _check_groups(t1, t2, es, groups)
