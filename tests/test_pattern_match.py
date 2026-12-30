from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from helpers import matches, one_pattern, patterns, seed_match, tree
from siblint.match import match_features
from siblint.pattern import MODE_DELETE, MODE_INSERT, MODE_REPLACE, GeneralizeOptions, anti_unify
from siblint.transplant import transplant
from test_tree import FUNCTIONS

# (language, before, after, sibling that must match, non-sibling that must not match exactly)
PAIRS = [
    (
        "python",
        "def a(d, k):\n    del d[k]\n",
        "def a(d, k):\n    d.pop(k, None)\n",
        "def b(cache, key):\n    del cache[key]\n",
        "def c(cache, key):\n    cache[key] = 1\n",
    ),
    (
        "python",
        "def a(p):\n    with open(p) as fh:\n        return fh.read()\n",
        "def a(p):\n    with open(p, encoding='utf-8') as fh:\n        return fh.read()\n",
        "def b(q):\n    with open(q) as fh:\n        return fh.readlines()\n",
        "def c(q):\n    with open(q, encoding='latin-1') as fh:\n        return fh.read()\n",
    ),
    (
        "javascript",
        "async function a() {\n  const r = load(1);\n  return r;\n}\n",
        "async function a() {\n  const r = await load(1);\n  return r;\n}\n",
        "async function b() {\n  const q = load(2);\n  return q;\n}\n",
        "async function c() {\n  const q = await load(2);\n  return q;\n}\n",
    ),
    (
        "typescript",
        "function a(x: Item): number {\n  return x.size - 1;\n}\n",
        "function a(x: Item): number {\n  return Math.max(0, x.size - 1);\n}\n",
        "function b(y: Item): number {\n  return y.size - 1;\n}\n",
        "function c(y: Item): number {\n  return Math.max(0, y.size - 1);\n}\n",
    ),
    (
        "go",
        "package p\n\nfunc a(x int) int {\n\tif x < 0 {\n\t\treturn 0\n\t}\n\treturn x\n}\n",
        "package p\n\nfunc a(x int) int {\n\tif x <= 0 {\n\t\treturn 0\n\t}\n\treturn x\n}\n",
        "package p\n\nfunc b(y int) int {\n\tif y < 0 {\n\t\treturn 0\n\t}\n\treturn y\n}\n",
        "package p\n\nfunc c(y int) int {\n\tif y <= 0 {\n\t\treturn 0\n\t}\n\treturn y\n}\n",
    ),
    (
        "rust",
        "fn a(v: &Vec<u8>) -> usize {\n    v.len() - 1\n}\n",
        "fn a(v: &Vec<u8>) -> usize {\n    v.len().saturating_sub(1)\n}\n",
        "fn b(w: &Vec<u8>) -> usize {\n    w.len() - 1\n}\n",
        "fn c(w: &Vec<u8>) -> usize {\n    w.len().saturating_sub(1)\n}\n",
    ),
]


def _exact_sites(pat, t):  # type: ignore[no-untyped-def]
    """Matches the pipeline would report with full structural agreement."""
    return [
        m
        for m in matches(pat, t)
        if match_features(pat, t, m)["exact_shape"] == 1.0 and transplant(pat, t, m) is not None
    ]


@pytest.mark.parametrize(("lang", "before", "after", "sibling", "fixed"), PAIRS)
def test_seed_sibling_and_fixed_site(lang, before, after, sibling, fixed) -> None:  # type: ignore[no-untyped-def]
    t1, _, pat = one_pattern(lang, before, after)
    # 1. the pattern matches the site it was derived from ...
    own = seed_match(pat, t1, matches(pat, t1))
    assert own is not None
    # 2. ... and transplanting there reproduces the human edit
    result = transplant(pat, t1, own)
    assert result is not None
    assert result[0].decode() == after
    # 3. an alpha-renamed sibling matches exactly and transplants to parsing code
    ts = tree(lang, sibling)
    found = [m for m in matches(pat, ts) if transplant(pat, ts, m) is not None]
    assert len(found) == 1
    feats = match_features(pat, ts, found[0])
    assert feats["exact_shape"] == 1.0
    assert feats["focus_sim"] == 1.0
    patched = transplant(pat, ts, found[0])
    assert patched is not None
    assert tree(lang, patched[0].decode()).error_count == 0
    # 4. a site that already carries the fix is not reported
    assert _exact_sites(pat, tree(lang, fixed)) == []
    # 5. the transplanted sibling is itself no longer a match
    assert _exact_sites(pat, tree(lang, patched[0].decode())) == []


def test_modes() -> None:
    _, _, rep = one_pattern("python", "x = a < b\n", "x = a <= b\n")
    assert rep.mode == MODE_REPLACE
    assert rep.n_sig == 1
    _, _, ins = one_pattern(
        "python",
        "def f(x):\n    y = g(x)\n    return y\n",
        "def f(x):\n    check(x)\n    y = g(x)\n    return y\n",
    )
    assert ins.mode == MODE_INSERT
    _, _, dele = one_pattern(
        "python",
        "def f(x):\n    log(x)\n    y = g(x)\n    return y\n",
        "def f(x):\n    y = g(x)\n    return y\n",
    )
    assert dele.mode == MODE_DELETE
    assert dele.n_sig >= 1


def test_signature_stays_concrete_and_untouched_names_become_holes() -> None:
    _, _, pat = one_pattern(
        "python", "def a(d, k):\n    del d[k]\n", "def a(d, k):\n    d.pop(k, None)\n"
    )
    assert pat.rendered == "del $1[$2]"
    assert pat.rendered_replacement == "$1.pop($2, None)"
    assert {v.text for v in pat.vars} >= {"d", "k"}
    # `del x.y` has a different deleted shape: not a match
    assert matches(pat, tree("python", "def b(o):\n    del o.attr\n")) == []


def test_non_linear_pattern_requires_consistent_bindings() -> None:
    before = "def a(n):\n    n = n + 1\n    return n\n"
    after = "def a(n):\n    n += 1\n    return n\n"
    _, _, pat = one_pattern("python", before, after)
    assert pat.rendered == "$1 = $1 + $2"
    consistent = tree("python", "def b(m):\n    m = m + 2\n    return m\n")
    inconsistent = tree("python", "def c(m, q):\n    m = q + 2\n    return m\n")
    assert len(matches(pat, consistent)) == 1
    assert matches(pat, inconsistent) == []
    # the ablation switch turns the requirement off
    assert len(matches(pat, inconsistent, consistent=False)) == 1


def test_inconsistent_context_lowers_similarity_but_does_not_reject() -> None:
    before = "def a(n):\n    n = n + step(n)\n    return n\n"
    after = "def a(n):\n    n = n - step(n)\n    return n\n"
    _, _, pat = one_pattern("python", before, after)
    same = tree("python", "def b(m):\n    m = m + step(m)\n    return m\n")
    mixed = tree("python", "def c(m, q):\n    m = q + step(m)\n    return m\n")
    f_same = match_features(pat, same, matches(pat, same)[0])
    hits = matches(pat, mixed)
    assert len(hits) == 1
    assert hits[0].conflicts > 0
    assert match_features(pat, mixed, hits[0])["ring_sim"] < f_same["ring_sim"]


def test_strict_mode_only_binds_leaves() -> None:
    before = "def a(buf, n):\n    return buf[:n]\n"
    after = "def a(buf, n):\n    return buf[:n + 1]\n"
    _, _, pat = one_pattern("python", before, after)
    loose_site = tree("python", "def b(data, size):\n    return data[:size * 2]\n")
    assert len(matches(pat, loose_site)) == 1
    assert matches(pat, loose_site, widen=False) == []
    m = matches(pat, loose_site)[0]
    assert m.widened
    out = transplant(pat, loose_site, m)
    assert out is not None
    assert "data[:size * 2 + 1]" in out[0].decode()


def test_context_ring_separates_lookalikes() -> None:
    before = "def a(items):\n    for it in items:\n        total = it.count\n    return total\n"
    after = "def a(items):\n    for it in items:\n        total = it.count or 0\n    return total\n"
    _, _, pat = one_pattern("python", before, after)
    near = tree(
        "python", "def b(rows):\n    for r in rows:\n        acc = r.count\n    return acc\n"
    )
    far = tree("python", "class K:\n    size = other.count\n")
    f_near = match_features(pat, near, matches(pat, near)[0])
    f_far = match_features(pat, far, matches(pat, far)[0])
    assert f_near["ring_sim"] > f_far["ring_sim"]
    # without the ring both look the same
    _, _, flat = patterns("python", before, after, GeneralizeOptions(ring=0, sibling_window=0))
    assert flat[0].ring == ()


def test_transplant_keeps_indentation_and_crlf() -> None:
    before = "def f(x):\n    y = g(x)\n    return y\n"
    after = "def f(x):\n    if x is None:\n        return None\n    y = g(x)\n    return y\n"
    _, _, pat = one_pattern("python", before, after)
    site = "class K:\r\n    def m(self, v):\r\n        w = g(v)\r\n        return w\r\n"
    ts = tree("python", site)
    ms = matches(pat, ts)
    assert len(ms) == 1
    out = transplant(pat, ts, ms[0])
    assert out is not None
    text = out[0].decode()
    assert "        if v is None:\r\n            return None\r\n        w = g(v)\r\n" in text
    assert "\n" not in text.replace("\r\n", "")


def test_rejects_transplants_that_do_not_parse() -> None:
    before = "f(a)\n"
    after = "f(a, key=1)\n"
    _, _, pat = one_pattern("python", before, after)
    empty_call = tree("python", "g()\n")
    for m in matches(pat, empty_call):
        assert transplant(pat, empty_call, m) is None


def test_anti_unify_laws() -> None:
    a = tree("python", "total = price * count + 1\n")
    b = tree("python", "area = width * width + 1\n")
    same = anti_unify(a, 0, a, 0)
    assert same.is_ground
    g = anti_unify(a, 0, b, 0)
    assert list(g.holes) == [("total", "area"), ("price", "width"), ("count", "width")]
    # the literal both sides share stays concrete
    assert "('integer', '1')" in repr(g.term)
    # symmetric up to swapping the hole texts
    back = anti_unify(b, 0, a, 0)
    assert [(y, x) for x, y in back.holes] == list(g.holes)
    # a repeated disagreement pair reuses one hole
    c = tree("python", "x = n + n\n")
    d = tree("python", "x = m + m\n")
    assert anti_unify(c, 0, d, 0).holes == (("n", "m"),)


@settings(max_examples=150, deadline=None)
@given(FUNCTIONS, st.data())
def test_generalized_edit_matches_and_reproduces_its_seed(src: str, data: st.DataObject) -> None:
    """Soundness on random single edits: the pattern finds its own seed and the
    transplant there rebuilds the edited program (modulo layout)."""
    t1 = tree("python", src)
    leaves = [
        i for i in range(len(t1)) if t1.is_leaf(i) and t1.text(i) in ("a", "b", "c", "x", "y")
    ]
    if not leaves:
        return
    victim = data.draw(st.sampled_from(leaves))
    repl = data.draw(st.sampled_from([b"zz", b"(a - 1)", b"a.q", b"f(a, 2)"]))
    mutated = src.encode()[: t1.start[victim]] + repl + src.encode()[t1.end[victim] :]
    t1b, t2, pats = patterns("python", src, mutated.decode())
    if t2.error_count or len(pats) != 1:
        return
    pat = pats[0]
    own = seed_match(pat, t1b, matches(pat, t1b))
    assert own is not None
    out = transplant(pat, t1b, own)
    assert out is not None
    assert tree("python", out[0].decode()).th[0] == t2.th[0]


@settings(max_examples=100, deadline=None)
@given(FUNCTIONS, st.data())
def test_matching_is_invariant_under_consistent_renaming(src: str, data: st.DataObject) -> None:
    t1 = tree("python", src)
    leaves = [
        i for i in range(len(t1)) if t1.is_leaf(i) and t1.text(i) in ("a", "b", "c", "x", "y")
    ]
    if not leaves:
        return
    victim = data.draw(st.sampled_from(leaves))
    mutated = src.encode()[: t1.start[victim]] + b"zz" + src.encode()[t1.end[victim] :]
    _, t2, pats = patterns("python", src, mutated.decode())
    if t2.error_count or len(pats) != 1:
        return
    pat = pats[0]
    table = {"a": "p1", "b": "p2", "c": "p3", "x": "p4", "y": "p5", "total": "p6"}
    renamed = bytearray()
    pos = 0
    data_b = src.encode()
    for i in range(len(t1)):
        if t1.is_leaf(i) and t1.text(i) in table:
            renamed += data_b[pos : t1.start[i]] + table[t1.text(i)].encode()
            pos = t1.end[i]
    renamed += data_b[pos:]
    tr = tree("python", renamed.decode())
    assert tr.sh[0] == t1.sh[0]
    n_orig = [m for m in matches(pat, t1) if match_features(pat, t1, m)["exact_shape"] == 1.0]
    n_ren = [m for m in matches(pat, tr) if match_features(pat, tr, m)["exact_shape"] == 1.0]
    # every exact site of the original has an exact counterpart after renaming,
    # unless the pattern pins a concrete (rewritten) name
    if not pat.sig_token_texts:
        assert len(n_ren) == len(n_orig)
