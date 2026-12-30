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
from siblint.pattern import indent_unit
from siblint.transplant import (
    Splice,
    _levels,
    _rebase,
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
def test_incremental_reparse_finds_errors_where_a_fresh_parse_does(
    lang: str, data: st.DataObject, text: str
) -> None:
    """Transplants are validated on an incrementally re-parsed tree.  Whether
    the patched file has syntax errors must be what a parse from scratch says:
    that is the whole decision for a file that parsed cleanly before.

    How many errors there are is not always the same (see the test below), and
    this property used to demand that it was."""
    src = SOURCES[lang].encode()
    start = data.draw(st.integers(0, len(src)))
    end = data.draw(st.integers(start, min(len(src), start + 12)))
    tree = parse(get_lang(lang), src)
    splice = Splice(start, end, text.encode())
    patched = apply_splice(src, splice)
    fresh = count_errors(get_lang(lang).parser.parse(patched))
    incremental = errors_after(tree, patched, splice)
    assert (incremental == 0) == (fresh == 0)
    # the original tree is left as it was: a second splice sees the same file
    assert errors_before(tree) == count_errors(get_lang(lang).parser.parse(src)) == 0
    assert errors_after(tree, patched, splice) == incremental


def test_broken_code_can_have_a_different_error_count_when_reparsed() -> None:
    """Found by the property above when it compared counts.  tree-sitter
    recovers from an error differently when it reuses parts of the old tree,
    so the two parses of code that does not parse can disagree on the number
    of errors.  They agree that there are some, which is what is relied on."""
    lang = get_lang("javascript")
    src = SOURCES["javascript"].encode()
    splice = Splice(8, 11, b" + 1")
    patched = apply_splice(src, splice)
    assert patched.startswith(b"function + 1a, b) {")
    assert errors_after(parse(lang, src), patched, splice) > 0
    assert count_errors(lang.parser.parse(patched)) > 0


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


# -- indentation of a transplant ---------------------------------------------

_TABS = "function load(path) {\n\tconst data = read(path);\n\treturn parse(data);\n}\n"
_TWO_SPACES = (
    "function loadUser(file) {\n  const text = read(file);\n  return parse(text);\n}\n\n"
    "function loadAll(dir) {\n  if (dir) {\n    const blob = read(dir);\n"
    "    return parse(blob);\n  }\n  return null;\n}\n"
)
_GUARD = "if ({0} === null) {{\n{1}throw new Error(`cannot read ${{{2}}}`);\n{3}}}\n"


def _added(patch: str | None) -> list[str]:
    assert patch is not None
    return [line[1:] for line in patch.splitlines() if line.startswith("+") and line[1:2] != "+"]


def test_nested_lines_of_a_transplant_use_the_sites_indentation(make_repo: RepoFactory) -> None:
    """The seed is indented with tabs, the sites with two spaces.  The lines the
    edit nests one level deeper used to keep the seed's tab after the site's
    spaces."""
    repo = make_repo({"a.js": _TABS, "b.js": _TWO_SPACES})
    edit(
        repo,
        "a.js",
        "\tconst data = read(path);\n",
        "\tconst data = read(path);\n\t" + _GUARD.format("data", "\t\t", "path", "\t"),
    )
    cands = siblint.check(repo)
    assert [c.location.start_line for c in cands] == [2, 8]
    assert _added(cands[0].patch) == [
        "  if (text === null) {",
        "    throw new Error(`cannot read ${file}`);",
        "  }",
    ]
    assert _added(cands[1].patch) == [
        "    if (blob === null) {",
        "      throw new Error(`cannot read ${dir}`);",
        "    }",
    ]


def test_nested_lines_of_a_transplant_become_tabs_at_a_tab_site(make_repo: RepoFactory) -> None:
    spaces = _TABS.replace("\t", "    ")
    tabs = _TWO_SPACES.replace("    ", "\t\t").replace("  ", "\t")
    repo = make_repo({"a.js": spaces, "b.js": tabs})
    edit(
        repo,
        "a.js",
        "    const data = read(path);\n",
        "    const data = read(path);\n    " + _GUARD.format("data", "        ", "path", "    "),
    )
    cands = siblint.check(repo)
    assert [c.location.start_line for c in cands] == [2, 8]
    assert _added(cands[0].patch) == [
        "\tif (text === null) {",
        "\t\tthrow new Error(`cannot read ${file}`);",
        "\t}",
    ]
    assert _added(cands[1].patch) == [
        "\t\tif (blob === null) {",
        "\t\t\tthrow new Error(`cannot read ${dir}`);",
        "\t\t}",
    ]


def test_code_a_transplant_moves_deeper_moves_by_the_sites_step(make_repo: RepoFactory) -> None:
    """Wrapping a statement moves its own lines one level in: one tab in the
    seed, four spaces at a site indented with four spaces."""
    seed = "def send(q, m):\n\tq.put(\n\t\tm,\n\t)\n\treturn q\n"
    site = "def emit(bus, event):\n    bus.put(\n        event,\n    )\n    return bus\n"
    repo = make_repo({"a.py": seed, "b.py": site})
    edit(
        repo,
        "a.py",
        "\tq.put(\n\t\tm,\n\t)\n",
        "\tif m is not None:\n\t\tq.put(\n\t\t\tm,\n\t\t)\n",
    )
    (cand,) = siblint.check(repo)
    assert _added(cand.patch) == [
        "    if event is not None:",
        "        bus.put(",
        "            event,",
        "        )",
    ]


def test_a_line_that_starts_with_the_sites_own_code_gets_the_sites_indentation(
    make_repo: RepoFactory,
) -> None:
    """The seed is at the top level, the site is in a function.  A line of the
    replacement that starts with code taken from the site used to be left at
    the seed's indentation, to the left of the lines around it."""
    seed = "import app\n\nlimit = app.read(key)\nprint(limit)\n"
    site = "import app\n\n\ndef quota(name):\n    size = app.read(name)\n    return size\n"
    repo = make_repo({"a.py": seed, "b.py": site})
    edit(
        repo,
        "a.py",
        "limit = app.read(key)\n",
        "limit = app.clamp(\n    app.read(key),\n    0,\n)\n",
    )
    (cand,) = siblint.check(repo)
    assert cand.location.path == "b.py"
    assert _added(cand.patch) == [
        "    size = app.clamp(",
        "        app.read(name),",
        "        0,",
        "    )",
    ]


@pytest.mark.parametrize(
    ("src", "unit"),
    [
        (b"", b""),
        (b"x = 1\ny = 2\n", b""),
        (b"def f():\n    return 1\n", b"    "),
        (b"def f():\r\n    return 1\r\n", b"    "),
        (b"def f():\n  if x:\n    return 1\n  return 2\n", b"  "),
        (b"func f() {\n\treturn\n}\n", b"\t"),
        # The one-space indentation of a block comment is not the step of the code.
        (b"/**\n * a\n * b\n */\nfunction f() {\n  g();\n  if (x) {\n    h();\n  }\n}\n", b"  "),
        # Nor is the width of an aligned continuation line.
        (b"def f(a,\n      b):\n    if a:\n        return b\n    return a\n", b"    "),
        # A file that mixes both is what most of its lines are.
        (b"if (a) {\n\tb();\n\tc();\n  d();\n}\n", b"\t"),
    ],
)
def test_indent_unit(src: bytes, unit: bytes) -> None:
    assert indent_unit(src) == unit


@pytest.mark.parametrize(
    ("indent", "unit", "levels"),
    [
        (b"\t\t", b"\t", 2),
        (b"    ", b"  ", 2),
        (b"", b"\t", 0),
        (b"   ", b"  ", None),
        (b" \t", b"\t", None),
        (b"  ", b"\t", None),
        (b"\t", b"", None),
    ],
)
def test_levels(indent: bytes, unit: bytes, levels: int | None) -> None:
    assert _levels(indent, unit) == levels


@settings(max_examples=200, deadline=None)
@given(
    lines=st.lists(
        st.tuples(st.integers(0, 3), st.sampled_from([b"a()", b"if (b) {", b"}", b""])),
        min_size=1,
        max_size=6,
    ),
    base=st.integers(0, 3),
    step=st.sampled_from([b"  ", b"    "]),
)
def test_rebase_between_tabs_and_spaces_is_exact(
    lines: list[tuple[int, bytes]], base: int, step: bytes
) -> None:
    """Code written with tabs, re-indented for a file that uses spaces, is the
    code written with spaces; and the other way round."""

    def render(unit: bytes, depth: int) -> bytes:
        body = b"\n".join((unit * (depth + n) + text) if text else b"" for n, text in lines)
        return b"x = {\n" + body

    tabs, spaces = render(b"\t", 1), render(step, base)
    assert _rebase(tabs, b"\t", step * base, b"\t", step) == spaces
    assert _rebase(spaces, step * base, b"\t", step, b"\t") == tabs
