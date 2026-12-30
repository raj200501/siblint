from __future__ import annotations

import itertools

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from helpers import tree
from siblint.langs import CLS_IDENT, get_lang, lang_for_path, language_names, spec_for_path

SAMPLES = {
    "python": "def f(a, b):\n    # note\n    return a[1:b] + g(a, key='x')\n",
    "javascript": "function f(a, b) { /* c */ return a.slice(1, b) + g(a, {key: 'x'}); }\n",
    "typescript": "function f(a: number[], b: number): number { return a[b] ?? g<T>(a); }\n",
    "tsx": "const C = (p: P) => <div className={p.x}>{p.y}</div>;\n",
    "go": "package p\n\nfunc f(a []int, b int) int {\n\t// c\n\treturn a[b] + g(a)\n}\n",
    "rust": "fn f(a: &[u8], b: usize) -> u8 {\n    // c\n    a[b] + g(a)\n}\n",
}


def test_all_languages_registered() -> None:
    assert set(SAMPLES) <= set(language_names())
    assert spec_for_path("x/y.py") is not None
    assert spec_for_path("x/y.unknown") is None
    assert lang_for_path("a.rs") is get_lang("rust")


@pytest.mark.parametrize("lang", sorted(SAMPLES))
def test_parse_clean_and_invariants(lang: str) -> None:
    t = tree(lang, SAMPLES[lang])
    assert t.error_count == 0
    n = len(t)
    assert t.parent[0] == -1
    for i in range(n):
        kids = t.children(i)
        assert all(t.parent[c] == i for c in kids)
        assert t.nxt[i] > i
        assert t.nxt[i] <= n
        if kids:
            assert kids[0] == i + 1
            assert t.nxt[kids[-1]] == t.nxt[i]
            for a, b in itertools.pairwise(kids):
                assert t.nxt[a] == b
                assert t.end[a] <= t.start[b]
        else:
            assert t.nxt[i] == i + 1
        assert t.start[i] <= t.end[i]
        if t.parent[i] >= 0:
            p = t.parent[i]
            assert t.start[p] <= t.start[i]
            assert t.end[i] <= t.end[p]
            assert t.height[p] > t.height[i]


def test_comments_and_whitespace_do_not_change_hashes() -> None:
    a = tree("python", "x = f(a,b)  # one\n\n\ny = [1,2]\n")
    b = tree("python", "x = f( a, b )\n# two\ny = [ 1, 2 ]\n")
    assert a.th[0] == b.th[0]
    assert a.sh[0] == b.sh[0]


def test_empty_brackets_ignore_inner_whitespace() -> None:
    assert tree("python", "foo( )\n").th[0] == tree("python", "foo()\n").th[0]
    assert (
        tree("go", "package p\nfunc f( ) { }\n").th[0]
        == tree("go", "package p\nfunc f() {}\n").th[0]
    )


def test_shape_hash_abstracts_names_but_not_structure() -> None:
    a = tree("python", "total = price * count\n")
    b = tree("python", "area = width * height\n")
    c = tree("python", "area = width + height\n")
    assert a.sh[0] == b.sh[0]
    assert a.th[0] != b.th[0]
    assert a.sh[0] != c.sh[0]


def test_strings_are_atomic_leaves() -> None:
    t = tree("python", "x = 'a b'\n")
    leaves = [t.text(i) for i in range(len(t)) if t.is_leaf(i)]
    assert "'a b'" in leaves


def test_syntax_errors_are_counted_not_fatal() -> None:
    t = tree("python", "def f(:\n    return (1\n")
    assert t.error_count > 0
    assert len(t) > 1


def test_line_helpers() -> None:
    t = tree("python", "a = 1\nb = 2\n")
    idents = [i for i in range(len(t)) if t.cls[i] == CLS_IDENT]
    assert [t.line_of_byte(t.start[i]) for i in idents] == [1, 2]
    assert t.column(t.start[idents[1]]) == 0


_NAMES = st.sampled_from(["a", "b", "c", "x", "y", "total"])
_EXPR = st.recursive(
    st.one_of(_NAMES, st.integers(0, 9).map(str)),
    lambda inner: st.one_of(
        st.tuples(inner, st.sampled_from(["+", "-", "*", "<", "=="]), inner).map(
            lambda t: f"({t[0]} {t[1]} {t[2]})"
        ),
        st.tuples(_NAMES, st.lists(inner, max_size=3)).map(lambda t: f"{t[0]}({', '.join(t[1])})"),
        st.tuples(_NAMES, inner).map(lambda t: f"{t[0]}[{t[1]}]"),
    ),
    max_leaves=6,
)
_STMT = st.one_of(
    st.tuples(_NAMES, _EXPR).map(lambda t: f"{t[0]} = {t[1]}"),
    _EXPR.map(lambda e: f"return {e}"),
    st.tuples(_EXPR, _NAMES, _EXPR).map(lambda t: f"if {t[0]}:\n        {t[1]} = {t[2]}"),
)
FUNCTIONS = st.lists(
    st.tuples(_NAMES, st.lists(_STMT, min_size=1, max_size=4)), min_size=1, max_size=3
).map(
    lambda fs: "".join(
        f"def {name}_{i}(a, b):\n" + "".join(f"    {s}\n" for s in body) + "\n"
        for i, (name, body) in enumerate(fs)
    )
)


@settings(max_examples=60, deadline=None)
@given(FUNCTIONS)
def test_generated_programs_parse_and_spans_nest(src: str) -> None:
    t = tree("python", src)
    assert t.error_count == 0
    for i in range(1, len(t)):
        p = t.parent[i]
        assert t.start[p] <= t.start[i] <= t.end[i] <= t.end[p]
    # reformatting with extra blank lines and comments changes no hash
    noisy = src.replace("\n\n", "\n\n# pad\n\n")
    assert tree("python", noisy).th[0] == t.th[0]
