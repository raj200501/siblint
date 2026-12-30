"""End-to-end runs of the CLI on repositories with the inputs that break tools:
syntax errors, very large files, binary content, renames, CRLF line endings,
bytes that are not UTF-8, deep nesting and generated code."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from conftest import RepoFactory, edit, git
from siblint.cli import main

SEED = "def drop(d, k):\n    del d[k]\n"
SIBLING = "def evict(cache, key):\n    del cache[key]\n"


def check(
    repo: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, dict[str, Any]]:
    """Run ``siblint check --format json`` in-process; exit code and document."""
    capsys.readouterr()
    code = main(["check", "--repo", str(repo), "--format", "json", *extra])
    captured = capsys.readouterr()
    assert captured.err == ""
    doc = json.loads(captured.out)
    assert isinstance(doc, dict)
    return code, doc


def sites(doc: dict[str, Any]) -> list[tuple[str, int]]:
    return [(c["location"]["path"], c["location"]["start_line"]) for c in doc["candidates"]]


def add(repo: Path, name: str, data: bytes) -> None:
    """Commit one more file, given as bytes."""
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"add {name}")


def fix_seed(repo: Path) -> None:
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")


# -- syntax errors ----------------------------------------------------------------


def test_sibling_in_a_file_that_does_not_parse(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = SIBLING + "\n\ndef oops(:\n    return [1, 2\n"
    repo = make_repo({"store.py": SEED, "broken.py": broken})
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("broken.py", 2)]
    # the patch does not have to repair the file, only not to break it further
    assert "+    cache.pop(key, None)\n" in doc["candidates"][0]["patch"]


def test_fix_that_does_not_parse(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED, "other.py": SIBLING})
    edit(repo, "store.py", "del d[k]", "d.pop(k, None")  # the author is not done typing
    code, doc = check(repo, capsys)
    assert code in (0, 1)
    for cand in doc["candidates"]:
        assert cand["location"]["path"] == "other.py"


def test_file_that_is_all_syntax_errors(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED, "noise.py": ")]}{[(" * 200 + "\n", "other.py": SIBLING})
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("other.py", 2)]


# -- very large files ---------------------------------------------------------------


def test_file_over_the_size_limit_is_not_searched(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    padding = "".join(f"V{i} = {i}\n" for i in range(110_000))
    assert len(padding) > 1_000_000
    repo = make_repo({"store.py": SEED, "big.py": SIBLING + padding, "other.py": SIBLING})
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("other.py", 2)]


def test_changed_file_over_the_size_limit_is_reported_as_skipped(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    padding = "".join(f"V{i} = {i}\n" for i in range(110_000))
    repo = make_repo({"store.py": SEED + padding, "other.py": SIBLING})
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 0
    assert doc["candidates"] == []
    assert [(s["path"], s["reason"]) for s in doc["skipped"]] == [("store.py", "too_large")]


def test_many_sites_in_one_long_file(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    body = "".join(f"def f{i}(d, k{i}):\n    del d[k{i}]\n\n\n" for i in range(2_000))
    repo = make_repo({"store.py": SEED, "many.py": body})
    fix_seed(repo)
    # A shape that occurs two thousand times is an idiom, not a missed
    # sibling: nothing reaches the default threshold.
    code, doc = check(repo, capsys)
    assert (code, doc["candidates"]) == (0, [])
    code, doc = check(repo, capsys, "--min-confidence", "0", "--max-candidates", "5")
    assert code == 1
    assert len(doc["candidates"]) == 5
    assert all(c["patch"] for c in doc["candidates"])
    assert doc["stats"]["raw_matches"] == 2000
    assert doc["stats"]["transplants"] == 5  # only what is reported is validated


# -- binary content -----------------------------------------------------------------


def test_binary_files_are_neither_searched_nor_fatal(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED, "other.py": SIBLING})
    add(repo, "blob.py", SIBLING.encode() + b"\0\0\x89PNG\r\n" + bytes(range(256)))
    add(repo, "image.png", b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4)
    fix_seed(repo)
    (repo / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(reversed(range(256))) * 4)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("other.py", 2)]
    assert [(s["path"], s["reason"]) for s in doc["skipped"]] == [("image.png", "binary")]


def test_changed_source_file_with_a_nul_byte(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"other.py": SIBLING})
    add(repo, "store.py", SEED.encode() + b"BLOB = '\0'\n")
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 0
    assert [(s["path"], s["reason"]) for s in doc["skipped"]] == [("store.py", "binary")]


# -- renames ------------------------------------------------------------------------


def test_fix_in_a_renamed_file(make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]) -> None:
    repo = make_repo({"store.py": SEED + "\n\n" + SIBLING, "pkg/other.py": SIBLING})
    git(repo, "mv", "store.py", "storage.py")
    edit(repo, "storage.py", "del d[k]", "d.pop(k, None)")
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("storage.py", 6), ("pkg/other.py", 2)]
    for cand in doc["candidates"]:
        assert cand["seed"]["path"] == "store.py"  # the seed is described as it was
    # the same change read from a patch file, against the tree before the rename
    patch = git(repo, "diff", "-M", "HEAD")
    git(repo, "stash", "-q")
    assert (repo / "store.py").exists()
    (repo / "fix.patch").write_text(patch)
    code, doc = check(repo, capsys, "--patch", str(repo / "fix.patch"))
    assert code == 1
    assert sites(doc) == [("store.py", 6), ("pkg/other.py", 2)]


# -- line endings -------------------------------------------------------------------


def test_crlf_file_keeps_its_line_endings_through_apply(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED})
    crlf = (SIBLING + "\n\ndef size(cache):\n    return len(cache)\n").replace("\n", "\r\n")
    add(repo, "win.py", crlf.encode())
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    (cand,) = doc["candidates"]
    assert (cand["location"]["path"], cand["location"]["start_line"]) == ("win.py", 2)
    assert main(["apply", "--repo", str(repo), cand["id"]]) == 0
    capsys.readouterr()
    patched = (repo / "win.py").read_bytes()
    assert patched == crlf.replace("del cache[key]", "cache.pop(key, None)").encode()
    assert check(repo, capsys)[0] == 0


def test_seed_with_crlf_and_sibling_with_lf(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"other.py": SIBLING})
    add(repo, "store.py", SEED.replace("\n", "\r\n").encode())
    data = (repo / "store.py").read_bytes()
    (repo / "store.py").write_bytes(data.replace(b"del d[k]", b"d.pop(k, None)"))
    code, doc = check(repo, capsys)
    assert code == 1
    (cand,) = doc["candidates"]
    assert "\r" not in cand["patch"]
    assert main(["apply", "--repo", str(repo), cand["id"]]) == 0
    capsys.readouterr()
    assert (repo / "other.py").read_bytes() == SIBLING.replace(
        "del cache[key]", "cache.pop(key, None)"
    ).encode()


# -- bytes that are not UTF-8 ---------------------------------------------------------


def test_latin1_file_is_patched_byte_for_byte(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED})
    latin = b"# -*- coding: latin-1 -*-\n# caf\xe9 \xfc\xdf\n" + SIBLING.encode()
    latin += b"\n\nNAME = 'Andr\xe9'\n"
    add(repo, "legacy.py", latin)
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    (cand,) = doc["candidates"]
    assert (cand["location"]["path"], cand["location"]["start_line"]) == ("legacy.py", 4)
    assert main(["apply", "--repo", str(repo), cand["id"]]) == 0
    capsys.readouterr()
    assert (repo / "legacy.py").read_bytes() == latin.replace(
        b"del cache[key]", b"cache.pop(key, None)"
    )


def test_site_on_a_line_that_is_not_utf8(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED})
    latin = b"def evict(cache, key):\n    del cache[key]  # cl\xe9\n"
    add(repo, "legacy.py", latin)
    fix_seed(repo)
    for fmt in ("text", "json", "sarif", "github"):
        capsys.readouterr()
        assert main(["check", "--repo", str(repo), "--format", fmt]) == 1
        capsys.readouterr().out.encode("utf-8")  # every format is UTF-8 text
    (cand,) = check(repo, capsys)[1]["candidates"]
    assert main(["apply", "--repo", str(repo), cand["id"]]) == 0
    capsys.readouterr()
    assert (repo / "legacy.py").read_bytes() == latin.replace(
        b"del cache[key]", b"cache.pop(key, None)"
    )


def test_file_name_that_is_not_utf8(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_repo({"store.py": SEED})
    try:
        with open(os.path.join(os.fsencode(repo), b"caf\xe9.py"), "wb") as stream:
            stream.write(SIBLING.encode())
    except OSError:
        pytest.skip("the file system refuses names that are not UTF-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add a latin-1 name")
    fix_seed(repo)
    for fmt in ("text", "json", "sarif", "github"):
        capsys.readouterr()
        assert main(["check", "--repo", str(repo), "--format", fmt]) == 1
        capsys.readouterr().out.encode("utf-8")
    (cand,) = check(repo, capsys)[1]["candidates"]
    assert cand["location"]["path"] == "caf\udce9.py"


# -- deep nesting -------------------------------------------------------------------


@pytest.mark.parametrize("depth", [200, 3_000])
def test_deeply_nested_code(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str], depth: int
) -> None:
    # one bracket per line: a single line this long would mark the file as minified
    nested = "DEEP = " + "[\n" * depth + "0" + "\n]" * depth + "\n"
    chain = "VALUE = (\n" + "1 +\n" * depth + "1\n)\n"
    repo = make_repo(
        {"store.py": SEED + nested, "other.py": SIBLING + chain, "deep.py": nested + chain}
    )
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("other.py", 2)]
    assert doc["stats"]["files"] == 3


def test_edit_inside_deeply_nested_code(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    depth = 1_500
    nested = "DEEP = " + "[\n" * depth + "first" + "\n]" * depth + "\n"
    repo = make_repo({"deep.py": nested, "other.py": nested.replace("DEEP", "ALSO")})
    edit(repo, "deep.py", "first", "second")
    code, doc = check(repo, capsys)
    assert code in (0, 1)
    assert doc["stats"]["edits"] == 1


# -- generated and vendored code -----------------------------------------------------


def test_generated_vendored_and_ignored_files_are_not_reported(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    minified = "function f(d,k){delete d[k]}" + ";var a=1" * 2_000 + "\n"
    repo = make_repo(
        {
            ".gitignore": "build/\n*.tmp.py\n",
            "store.py": SEED,
            "other.py": SIBLING,
            "api_pb2.py": SIBLING,
            "vendor/lib.py": SIBLING,
            "node_modules/pkg/index.py": SIBLING,
            "marked.py": "# Code generated by protoc-gen-x. DO NOT EDIT.\n" + SIBLING,
            "app.min.js": minified,
        }
    )
    (repo / "build").mkdir()
    (repo / "build" / "out.py").write_text(SIBLING)
    (repo / "scratch.tmp.py").write_text(SIBLING)
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("other.py", 2)]


def test_suppression_comment_and_baseline_file(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    quiet = "def evict(cache, key):\n    del cache[key]  # siblint: ignore\n"
    repo = make_repo(
        {"store.py": SEED, "other.py": SIBLING, "quiet.py": quiet, "third.py": SIBLING}
    )
    fix_seed(repo)
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("other.py", 2), ("third.py", 2)]
    baseline = {"version": 1, "ignored": [doc["candidates"][0]["id"]]}
    (repo / ".siblint-baseline.json").write_text(json.dumps(baseline))
    code, doc = check(repo, capsys)
    assert code == 1
    assert sites(doc) == [("third.py", 2)]


# -- every language, end to end -------------------------------------------------------

LANGUAGES = {
    "python": (
        "a.py",
        "def drop(d, k):\n    del d[k]\n\n\ndef evict(cache, key):\n    del cache[key]\n",
        ("del d[k]", "d.pop(k, None)"),
        "+    cache.pop(key, None)\n",
    ),
    "javascript": (
        "a.js",
        "function drop(d, k) {\n  delete d[k];\n}\n\n"
        "function evict(cache, key) {\n  delete cache[key];\n}\n",
        ("delete d[k];", "d.delete(k);"),
        "+  cache.delete(key);\n",
    ),
    "typescript": (
        "a.ts",
        "export function total(xs: number[]): number {\n  return xs.reduce((a, b) => a + b);\n}\n\n"
        "export function count(ys: number[]): number {\n  return ys.reduce((a, b) => a + b);\n}\n",
        ("xs.reduce((a, b) => a + b)", "xs.reduce((a, b) => a + b, 0)"),
        "+  return ys.reduce((a, b) => a + b, 0);\n",
    ),
    "tsx": (
        "a.tsx",
        "export const A = (p: { n: string }) => <b title={p.n}>{p.n}</b>;\n"
        "export const B = (q: { m: string }) => <b title={q.m}>{q.m}</b>;\n",
        ("title={p.n}", "title={p.n.trim()}"),
        "+export const B = (q: { m: string }) => <b title={q.m.trim()}>{q.m}</b>;\n",
    ),
    "go": (
        "a.go",
        "package a\n\nfunc first(xs []int) int {\n\treturn xs[0]\n}\n\n"
        "func head(ys []int) int {\n\treturn ys[0]\n}\n",
        ("return xs[0]", "if len(xs) == 0 {\n\t\treturn 0\n\t}\n\treturn xs[0]"),
        "+\tif len(ys) == 0 {\n",
    ),
    "rust": (
        "a.rs",
        "fn first(xs: &[u8]) -> u8 {\n    xs[0]\n}\n\nfn head(ys: &[u8]) -> u8 {\n    ys[0]\n}\n",
        ("    xs[0]\n", "    xs.first().copied().unwrap_or(0)\n"),
        "+    ys.first().copied().unwrap_or(0)\n",
    ),
}


@pytest.mark.parametrize("language", sorted(LANGUAGES))
def test_check_explain_apply_in_every_language(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str], language: str
) -> None:
    name, source, (old, new), expected = LANGUAGES[language]
    repo = make_repo({name: source})
    edit(repo, name, old, new)
    code, doc = check(repo, capsys)
    assert code == 1
    (cand,) = doc["candidates"]
    assert cand["location"]["path"] == name
    assert expected in cand["patch"]
    assert main(["explain", "--repo", str(repo), cand["id"]]) == 0
    assert cand["id"] in capsys.readouterr().out
    assert main(["apply", "--repo", str(repo), cand["id"]]) == 0
    capsys.readouterr()
    assert expected[1:] in (repo / name).read_text()
    assert check(repo, capsys)[0] == 0
