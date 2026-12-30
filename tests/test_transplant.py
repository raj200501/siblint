from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import siblint
from conftest import RepoFactory, edit
from siblint import Config
from siblint.api import FAILED_TRANSPLANT_FACTOR
from siblint.langs import get_lang
from siblint.transplant import (
    Splice,
    _reparse,
    _same_syntax,
    apply_splice,
    errors_after,
    errors_before,
)
from siblint.tree import count_errors, parse

SOURCES = {
    "python": (
        "import os\n\n\ndef f(a, b):\n    if a:\n        return [a, b]\n"
        "    return {'k': os.sep}\n\n\nclass C:\n    x = (1, 2)\n"
    ),
    "javascript": "function f(a, b) {\n  if (a) { return [a, b]; }\n  return {k: `t${a}`};\n}\n",
    "go": (
        "package p\n\nfunc f(a int) []int {\n\tif a > 0 {\n\t\treturn []int{a}\n\t}\n"
        "\treturn nil\n}\n"
    ),
    "rust": (
        "fn f(a: u8) -> Vec<u8> {\n    if a > 0 {\n        return vec![a];\n    }\n"
        "    Vec::new()\n}\n"
    ),
}
FRAGMENTS = ["", "x", "(", ")", "{", "}", "[", ", y", "\n", " + 1", "'", "return", ";", "if ("]


@settings(max_examples=300, deadline=None)
@given(
    lang=st.sampled_from(sorted(SOURCES)),
    data=st.data(),
    text=st.sampled_from(FRAGMENTS),
)
def test_incremental_reparse_counts_errors_like_a_fresh_parse(
    lang: str, data: st.DataObject, text: str
) -> None:
    """Transplants are validated on an incrementally re-parsed tree; the count
    of syntax errors must be the one a parse from scratch would give."""
    src = SOURCES[lang].encode()
    start = data.draw(st.integers(0, len(src)))
    end = data.draw(st.integers(start, min(len(src), start + 12)))
    tree = parse(get_lang(lang), src)
    splice = Splice(start, end, text.encode())
    patched = apply_splice(src, splice)
    fresh = count_errors(get_lang(lang).parser.parse(patched))
    assert errors_after(tree, patched, splice) == fresh
    # the original tree is left as it was: a second splice sees the same file
    assert errors_before(tree) == count_errors(get_lang(lang).parser.parse(src)) == 0
    assert errors_after(tree, patched, splice) == fresh


def test_count_errors_sees_errors_and_missing_nodes() -> None:
    lang = get_lang("python")
    assert count_errors(lang.parser.parse(b"x = (1, 2)\n")) == 0
    assert count_errors(lang.parser.parse(b"x = (1, 2\n")) >= 1
    assert count_errors(lang.parser.parse(b"def f(:\n    pass\n")) >= 1


MANY = "".join(f"def f{i}(d, k{i}):\n    del d[k{i}]\n\n\n" for i in range(30))


def _repo(make_repo: RepoFactory) -> Path:
    repo = make_repo({"m.py": "def seed(d, k):\n    del d[k]\n\n\n" + MANY})
    edit(repo, "m.py", "    del d[k]\n", "    d.pop(k, None)\n")
    return repo


def test_max_candidates_is_a_prefix_of_the_full_ranking(make_repo: RepoFactory) -> None:
    repo = _repo(make_repo)
    everything = siblint.check(repo)
    assert len(everything) == 30
    for limit in (1, 7, 30, 99):
        some = siblint.check(repo, config=Config(max_candidates=limit))
        assert [c.id for c in some] == [c.id for c in everything[:limit]]
        assert [c.patch for c in some] == [c.patch for c in everything[:limit]]


def test_limits_do_not_change_ids(make_repo: RepoFactory) -> None:
    """Ids are assigned before the expensive step, in file order, so neither
    the threshold nor the transplant filter can renumber a candidate."""
    repo = _repo(make_repo)
    ids = {c.location.start_line: c.id for c in siblint.check(repo)}
    for config in (
        Config(min_confidence=0.9),
        Config(max_candidates=3),
        Config(transplant_filter=False),
    ):
        for c in siblint.check(repo, config=config):
            assert ids[c.location.start_line] == c.id


def test_failed_transplant_is_demoted_when_the_filter_is_off(make_repo: RepoFactory) -> None:
    repo = make_repo(
        {
            "calls.py": (
                "def a(log, x):\n    log.send(x)\n\n\n"
                "def b(log, y):\n    log.send(y)\n\n\n"
                "def c(log):\n    log.send()\n"
            )
        }
    )
    edit(repo, "calls.py", "log.send(x)", "log.send(x, flush=True)")
    kept = {c.location.start_line: c for c in siblint.check(repo)}
    loose = {
        c.location.start_line: c
        for c in siblint.check(repo, config=Config(transplant_filter=False))
    }
    assert set(kept) < set(loose)
    for line, cand in loose.items():
        if line in kept:
            assert cand.patch is not None
            assert cand.confidence == kept[line].confidence
        else:
            assert cand.patch is None
            assert cand.features["transplant"] == 0.0
            assert cand.confidence <= FAILED_TRANSPLANT_FACTOR


def test_a_change_of_brackets_or_dots_is_a_real_edit(make_repo: RepoFactory) -> None:
    """The normalized tree has no brackets and no dots, but they decide the kind
    of the node around them: a generator is not a list, ``ast.Str`` is not
    ``astStr``.  Such a transplant must not be mistaken for a layout change."""
    repo = make_repo(
        {
            "deg.py": (
                "def a(G1):\n    d1 = (d for n, d in G1.degree())\n    return max(d1)\n\n\n"
                "def b(G2):\n    d2 = (d for n, d in G2.degree())\n    return max(d2)\n"
            ),
            "rw.py": (
                "import ast\n\n\ndef a(x):\n    return ast.Str(x)\n\n\n"
                "def b(y):\n    return ast.Str(y)\n"
            ),
        }
    )
    edit(repo, "deg.py", "(d for n, d in G1.degree())", "[d for n, d in G1.degree()]")
    edit(repo, "rw.py", "ast.Str(x)", "astStr(x)")
    patches = {(c.location.path, c.location.start_line): c.patch for c in siblint.check(repo)}
    assert set(patches) == {("deg.py", 7), ("rw.py", 9)}
    assert "+    d2 = [d for n, d in G2.degree()]\n" in (patches[("deg.py", 7)] or "")
    assert "+    return astStr(y)\n" in (patches[("rw.py", 9)] or "")


def test_a_transplant_that_changes_only_layout_is_dropped(make_repo: RepoFactory) -> None:
    """Swapping two arguments that are the same expression changes nothing,
    however the site happens to be laid out."""
    repo = make_repo(
        {
            "swap.py": (
                "def a(p, q):\n    return pair(p, q)\n\n\n"
                "def b(r):\n    return pair(lambda: r,\n                lambda: r)\n\n\n"
                "def c(s, t):\n    return pair(s, t)\n"
            )
        }
    )
    edit(repo, "swap.py", "pair(p, q)", "pair(q, p)")
    assert [c.location.start_line for c in siblint.check(repo)] == [11]
    loose = siblint.check(repo, config=Config(transplant_filter=False))
    assert {c.location.start_line: c.patch is not None for c in loose} == {6: False, 11: True}


def test_whitespace_inside_a_string_is_not_layout(make_repo: RepoFactory) -> None:
    repo = make_repo(
        {
            "msg.py": (
                'def a(log):\n    log.warn("file  not found")\n\n\n'
                'def b(log):\n    log.warn("file  not found")\n'
            )
        }
    )
    edit(repo, "msg.py", '"file  not found"', '"file not found"')
    found = siblint.check(repo)
    assert [c.location.start_line for c in found] == [6]
    assert '+    log.warn("file not found")\n' in (found[0].patch or "")


def test_a_name_the_site_does_not_bind_is_taken_from_the_seed(make_repo: RepoFactory) -> None:
    """The inserted ``dict`` also occurs next to the seed, which makes it a
    hole.  A site without that neighbour binds nothing to the hole; the patch
    then uses the seed's own text, and says so."""
    repo = make_repo(
        {
            "paths.py": (
                "def a(nx, g):\n"
                "    p = nx.shortest_path(g.cycle)\n"
                "    assert p == dict(nx.all_pairs(g.cycle))\n\n\n"
                "def b(nx, g):\n"
                "    p = nx.shortest_path(g.grid)\n"
                "    assert p[0] == [0]\n"
            )
        }
    )
    edit(repo, "paths.py", "p = nx.shortest_path(g.cycle)", "p = dict(nx.shortest_path(g.cycle))")
    found = siblint.check(repo)
    assert [c.location.start_line for c in found] == [7]
    assert "+    p = dict(nx.shortest_path(g.grid))\n" in (found[0].patch or "")
    assert found[0].features["seed_names"] == 1.0
    assert any("`dict`" in line and "seed" in line for line in found[0].evidence)


@pytest.mark.parametrize(
    ("lang", "src", "old", "new", "same"),
    [
        # the same tokens, laid out differently
        ("python", "x = f(a, b)\n", "a, b", "a,\n      b", True),
        ("go", "package p\n\nvar x = f(a, b)\n", "a, b", "a,b", True),
        # indentation is syntax in Python
        ("python", "if a:\n    b = 1\n    c = 2\n", "\n    c = 2", "\nc = 2", False),
        # white space inside a token
        ("python", 'x = "a  b"\n', '"a  b"', '"a b"', False),
        ("javascript", "x = `a  b`;\n", "`a  b`", "`a b`", False),
        # white space that separates tokens
        ("python", "x = not a\n", "not a", "nota", False),
        ("rust", "fn f() { let a = 1; }\n", "let a", "leta", False),
    ],
)
def test_same_syntax_tells_layout_from_code(
    lang: str, src: str, old: str, new: str, same: bool
) -> None:
    """The cases the byte comparison cannot decide: text that is equal once
    white space is removed."""
    data = src.encode()
    assert old.encode().translate(None, b" \t\r\n") == new.encode().translate(None, b" \t\r\n")
    start = data.index(old.encode())
    splice = Splice(start, start + len(old.encode()), new.encode())
    tree = parse(get_lang(lang), data)
    patched = apply_splice(data, splice)
    for keep_parse in (True, False):
        if not keep_parse:
            tree.ts = None  # a tree that did not keep its parse is parsed again
        reparsed = _reparse(tree, patched, splice)
        assert _same_syntax(tree, reparsed, patched, splice) is same


def test_only_validates_the_candidates_it_is_asked_for(make_repo: RepoFactory) -> None:
    """``explain`` and ``apply`` name their candidates.  Finding them must not
    cost a re-parse for every other match of the diff."""
    repo = _repo(make_repo)
    everything = siblint.run(repo)
    assert everything.stats["transplants"] == 30
    wanted = everything.candidates[17]
    report = siblint.run(repo, config=Config(only=(wanted.id,)))
    assert [c.id for c in report.candidates] == [wanted.id]
    assert report.candidates[0].patch == wanted.patch
    assert report.stats["transplants"] == 1
    # a prefix of an id selects like the full id; an unknown id selects nothing
    prefix = siblint.run(repo, config=Config(only=(wanted.id[:9],)))
    assert wanted.id in [c.id for c in prefix.candidates]
    assert prefix.stats["transplants"] < 30
    assert siblint.run(repo, config=Config(only=("SIB-nothing",))).candidates == ()
