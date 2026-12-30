from __future__ import annotations

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

import siblint
from conftest import RepoFactory, edit
from siblint import Config
from siblint.api import FAILED_TRANSPLANT_FACTOR
from siblint.langs import get_lang
from siblint.transplant import Splice, apply_splice, errors_after, errors_before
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
