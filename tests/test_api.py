from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import siblint
from conftest import RepoFactory, edit, git
from siblint import Config
from siblint.api import BASELINE_FILE, write_baseline

PY = {
    "store.py": (
        "def drop(d, k):\n    del d[k]\n\n\n"
        "def evict(cache, key):\n    del cache[key]\n\n\n"
        "def clear(cache):\n    cache.clear()\n"
    ),
    "pkg/other.py": "def forget(seen, name):\n    del seen[name]\n",
}


def _fix_py(repo: Path) -> None:
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")


def test_check_working_tree_against_head(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    cands = siblint.check(repo)
    assert [(c.location.path, c.location.start_line) for c in cands] == [
        ("store.py", 6),
        ("pkg/other.py", 2),
    ]
    first = cands[0]
    assert first.analysis == "pattern"
    assert first.id.startswith("SIB-")
    assert len(first.id) == 16
    assert first.snippet == "del cache[key]"
    assert first.patch is not None
    assert "-    del cache[key]" in first.patch
    assert "+    cache.pop(key, None)" in first.patch
    assert {b.hole: (b.seed, b.site) for b in first.bindings} == {
        "$1": ("d", "cache"),
        "$2": ("k", "key"),
    }
    assert 0.0 < cands[1].confidence <= first.confidence <= 1.0
    assert first.seed.path == "store.py"
    assert first.seed.start_line == 2
    assert first.seed.pattern == "del $1[$2]"


def test_clean_diff_has_no_candidates(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    edit(repo, "store.py", "cache.clear()", "cache.clear()  # same")
    assert siblint.check(repo) == []
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")
    edit(repo, "store.py", "del cache[key]", "cache.pop(key, None)")
    edit(repo, "pkg/other.py", "del seen[name]", "seen.pop(name, None)")
    assert siblint.check(repo) == []


def test_patch_input_applied_or_not(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    patch = git(repo, "diff")
    applied = siblint.check(repo, patch)
    git(repo, "checkout", "--", ".")
    unapplied = siblint.check(repo, patch)
    assert [c.id for c in applied] == [c.id for c in unapplied]
    assert len(applied) == 2
    patch_file = repo.parent / "fix.patch"
    patch_file.write_text(patch)
    assert [c.id for c in siblint.check(repo, patch_file)] == [c.id for c in applied]


def test_ids_are_stable_across_unrelated_edits(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    before = {c.id for c in siblint.check(repo)}
    edit(repo, "store.py", "def clear(cache):", "# a comment\n\n\ndef clear(cache):")
    edit(repo, "pkg/other.py", "def forget", "X = 1\n\n\ndef forget")
    git(repo, "add", "pkg/other.py")
    assert {c.id for c in siblint.check(repo)} == before


CASES = [
    (
        "a.js",
        "async function a() {\n  const r = load(1);\n  return r;\n}\n\n"
        "async function b() {\n  const q = load(2);\n  return q;\n}\n",
        ("const r = load(1);", "const r = await load(1);"),
        "+  const q = await load(2);",
    ),
    (
        "a.ts",
        "export function a(x: Item): number {\n  return x.size - 1;\n}\n\n"
        "export function b(y: Item): number {\n  return y.size - 1;\n}\n",
        ("return x.size - 1;", "return Math.max(0, x.size - 1);"),
        "+  return Math.max(0, y.size - 1);",
    ),
    (
        "a.go",
        "package p\n\nfunc a(x int) int {\n\tif x < 0 {\n\t\treturn 0\n\t}\n\treturn x\n}\n\n"
        "func b(y int) int {\n\tif y < 0 {\n\t\treturn 0\n\t}\n\treturn y\n}\n",
        ("if x < 0 {", "if x <= 0 {"),
        "+\tif y <= 0 {",
    ),
    (
        "a.rs",
        "fn a(v: &Vec<u8>) -> usize {\n    v.len() - 1\n}\n\n"
        "fn b(w: &Vec<u8>) -> usize {\n    w.len() - 1\n}\n",
        ("v.len() - 1", "v.len().saturating_sub(1)"),
        "+    w.len().saturating_sub(1)",
    ),
]


@pytest.mark.parametrize(("name", "content", "change", "expected"), CASES)
def test_each_language_end_to_end(make_repo, name, content, change, expected) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo({name: content})
    edit(repo, name, *change)
    cands = siblint.check(repo)
    assert len(cands) == 1
    assert cands[0].patch is not None
    assert expected in cands[0].patch


def test_suppression_comment_and_baseline(make_repo: RepoFactory) -> None:
    files = dict(PY)
    files["store.py"] = files["store.py"].replace(
        "    del cache[key]", "    del cache[key]  # siblint: ignore"
    )
    repo = make_repo(files)
    _fix_py(repo)
    cands = siblint.check(repo)
    assert [c.location.path for c in cands] == ["pkg/other.py"]
    write_baseline(repo / BASELINE_FILE, cands)
    assert siblint.check(repo) == []
    assert json.loads((repo / BASELINE_FILE).read_text())["ignored"] == [cands[0].id]


def test_suppression_on_previous_line_and_by_id(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    target = next(c for c in siblint.check(repo) if c.location.path == "pkg/other.py")
    edit(repo, "pkg/other.py", "    del seen", f"    # siblint: ignore[{target.id}]\n    del seen")
    git(repo, "add", "pkg/other.py")
    git(repo, "commit", "-q", "-m", "suppress")
    _ = siblint.check(repo)
    assert [c.location.path for c in siblint.check(repo)] == ["store.py"]


def test_thresholds_and_limits(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    assert len(siblint.check(repo, config=Config(max_candidates=1))) == 1
    assert siblint.check(repo, config=Config(min_confidence=1.01)) == []


def test_report_statistics_and_skips(make_repo: RepoFactory) -> None:
    files = dict(PY)
    files["blob.py"] = "x = 1\n"
    repo = make_repo(files)
    _fix_py(repo)
    (repo / "new_file.py").write_text("y = 2\n")
    (repo / "blob.py").write_bytes(b"x = 1\0\0\n")
    git(repo, "add", "-A")
    report = siblint.run(repo)
    assert report.stats["edits"] == 1.0
    assert report.stats["files"] >= 2.0
    assert {(s.path, s.reason) for s in report.skipped} >= {("new_file.py", "added")}
    assert len(report.candidates) == 2


def test_enumeration_parity(make_repo: RepoFactory) -> None:
    repo = make_repo(
        {
            "codec.py": (
                "def encode(kind, v):\n"
                "    if kind == 'int':\n        return str(v)\n"
                "    elif kind == 'bool':\n        return 'y' if v else 'n'\n"
                "    elif kind == 'str':\n        return v\n"
                "    raise ValueError(kind)\n\n\n"
                "def decode(kind, s):\n"
                "    if kind == 'int':\n        return int(s)\n"
                "    elif kind == 'bool':\n        return s == 'y'\n"
                "    elif kind == 'str':\n        return s\n"
                "    raise ValueError(kind)\n\n\n"
                "SIZES = {'int': 8, 'bool': 1, 'str': 0}\n"
                "COLORS = {'red': 1, 'green': 2}\n"
            )
        }
    )
    edit(
        repo,
        "codec.py",
        "    elif kind == 'str':\n        return v\n",
        "    elif kind == 'str':\n        return v\n"
        "    elif kind == 'float':\n        return repr(v)\n",
    )
    cands = [c for c in siblint.check(repo) if c.analysis == "parity"]
    assert [(c.location.start_line, c.patch) for c in cands] == [(14, None), (23, None)]
    assert all("`float`" in c.message for c in cands)
    assert all(c.id.startswith("SIB-") for c in cands)
    assert siblint.check(repo, config=Config(parity=False)) == [] or all(
        c.analysis == "pattern" for c in siblint.check(repo, config=Config(parity=False))
    )


def test_candidate_id_follows_the_documented_recipe(make_repo: RepoFactory) -> None:
    """docs/SCHEMA.md, "Stable ids": recompute the id from the report alone."""
    files = dict(PY)
    files["store.py"] += "\n\ndef evict_again(cache, key):\n    del cache[key]\n"
    repo = make_repo(files)
    _fix_py(repo)
    cands = siblint.check(repo)
    assert len(cands) == 3
    ordinals: dict[tuple[str, str, str], int] = {}
    for c in sorted(cands, key=lambda c: (c.location.path, c.location.start_byte)):
        collapsed = " ".join(c.snippet.split())
        key = (c.seed.pattern_id, c.location.path, collapsed)
        ordinal = ordinals.get(key, 0)
        ordinals[key] = ordinal + 1
        digest = hashlib.sha256()
        for part in (c.analysis, c.seed.pattern_id, c.location.path, collapsed, str(ordinal)):
            digest.update(part.encode() + b"\0")
        assert c.id == "SIB-" + digest.hexdigest()[:12]
    # two textually identical sites in one file still get distinct ids
    assert len({c.id for c in cands}) == 3


def test_insert_pattern_meets_an_empty_container(make_repo: RepoFactory) -> None:
    """An insertion can match a parent with no children at all, e.g. ``g()``.

    Such a site has no anchor node to report; the parent itself is the site.
    """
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
    for config in (Config(), Config(transplant_filter=False)):
        cands = siblint.check(repo, config=config)
        assert ("calls.py", 6) in [(c.location.path, c.location.start_line) for c in cands]
        for cand in cands:
            assert 1 <= cand.location.start_line <= cand.location.end_line <= 10
