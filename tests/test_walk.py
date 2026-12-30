from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from siblint.walk import (
    GitIgnore,
    WalkOptions,
    classify_generated,
    is_binary,
    iter_source_files,
)


def write(root: Path, files: dict[str, str | bytes]) -> None:
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())


def walk(root: Path, **options: object) -> tuple[list[str], dict[str, str]]:
    files, skipped = iter_source_files(root, WalkOptions(**options))  # type: ignore[arg-type]
    return [f.path for f in files], {s.path: s.reason for s in skipped}


def ignored(rules: str, path: str, *, is_dir: bool = False, base: str = "") -> bool:
    return GitIgnore().with_patterns(base, rules).is_ignored(path, is_dir)


# -- gitignore rules, one by one --------------------------------------------

RULES = [
    # (rules, path, is_dir, ignored)
    ("*.log", "a.log", False, True),
    ("*.log", "deep/er/a.log", False, True),
    ("*.log", "a.logs", False, False),
    ("build", "build", True, True),
    ("build", "src/build", True, True),
    ("build", "src/build/x.py", False, True),
    ("build/", "build", False, False),  # directory-only pattern, but a file
    ("build/", "build", True, True),
    ("/top.py", "top.py", False, True),
    ("/top.py", "sub/top.py", False, False),
    ("doc/frotz", "doc/frotz", False, True),
    ("doc/frotz", "a/doc/frotz", False, False),  # a slash in the middle anchors
    ("a/*.py", "a/x.py", False, True),
    ("a/*.py", "a/b/x.py", False, False),  # * does not cross a slash
    ("**/gen", "gen", True, True),
    ("**/gen", "x/y/gen", True, True),
    ("gen/**", "gen/x/y.py", False, True),
    ("a/**/z.py", "a/z.py", False, True),
    ("a/**/z.py", "a/b/c/z.py", False, True),
    ("a/**/z.py", "b/a/z.py", False, False),
    ("?.py", "a.py", False, True),
    ("?.py", "ab.py", False, False),
    ("[ab].py", "a.py", False, True),
    ("[ab].py", "c.py", False, False),
    ("[!ab].py", "c.py", False, True),
    ("[a-c]x.py", "bx.py", False, True),
    ("\\#x.py", "#x.py", False, True),
    ("# comment", "# comment", False, False),
    ("\\!x.py", "!x.py", False, True),
    ("x.py   ", "x.py", False, True),  # trailing spaces are dropped
    ("x.py\\ ", "x.py ", False, True),  # unless quoted
    ("*.py\n!keep.py", "keep.py", False, False),
    ("*.py\n!keep.py", "other.py", False, True),
    ("!keep.py\n*.py", "keep.py", False, True),  # the last matching line wins
    ("dir/\n!dir/keep.py", "dir/keep.py", False, True),  # no way back into an ignored dir
    ("", "anything.py", False, False),
]


@pytest.mark.parametrize(("rules", "path", "is_dir", "expected"), RULES)
def test_gitignore_rule(rules: str, path: str, is_dir: bool, expected: bool) -> None:
    assert ignored(rules, path, is_dir=is_dir) is expected


def test_gitignore_precedence_between_files() -> None:
    outer = GitIgnore().with_patterns("", "*.py\n")
    inner = outer.with_patterns("pkg", "!keep.py\n/local.txt\n")
    assert inner.is_ignored("pkg/x.py", False)
    assert not inner.is_ignored("pkg/keep.py", False)  # the deeper file overrides
    assert inner.is_ignored("keep.py", False)  # but only below its directory
    assert inner.is_ignored("pkg/local.txt", False)
    assert not inner.is_ignored("pkg/sub/local.txt", False)  # anchored at pkg/
    assert not inner.is_ignored("other/local.txt", False)


# -- the walk ----------------------------------------------------------------


def test_walk_lists_supported_files_in_order(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "b.py": "x = 1\n",
            "a/c.go": "package a\n",
            "a/d.rs": "fn d() {}\n",
            "a/e.ts": "export const e = 1;\n",
            "a/f.jsx": "const f = 1;\n",
            "README.md": "not source\n",
            "data.json": "{}\n",
        },
    )
    files, skipped = walk(tmp_path)
    assert files == ["a/c.go", "a/d.rs", "a/e.ts", "a/f.jsx", "b.py"]
    assert skipped == {}
    info = iter_source_files(tmp_path)[0][0]
    assert info.abspath == str(tmp_path / "a" / "c.go")
    assert info.size == len("package a\n")
    assert info.mtime_ns > 0


def test_walk_respects_gitignore_at_every_level(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            ".gitignore": "ignored_dir/\n*.tmp.py\n",
            "keep.py": "",
            "x.tmp.py": "",
            "ignored_dir/a.py": "",
            "pkg/.gitignore": "/local.py\n!x.tmp.py\n",
            "pkg/local.py": "",
            "pkg/x.tmp.py": "",
            "pkg/sub/local.py": "",
            ".git/info/exclude": "excluded.py\n",
            "excluded.py": "",
        },
    )
    files, _ = walk(tmp_path)
    assert files == ["keep.py", "pkg/sub/local.py", "pkg/x.tmp.py"]


def test_walk_extra_excludes_and_custom_predicate(tmp_path: Path) -> None:
    write(tmp_path, {"a.py": "", "gen/b.py": "", "notes.txt": ""})
    assert walk(tmp_path, extra_excludes=("gen/",))[0] == ["a.py"]
    files, _ = iter_source_files(tmp_path, supported=lambda p: p.endswith(".txt"))
    assert [f.path for f in files] == ["notes.txt"]


def test_walk_skips_with_reasons(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "ok.py": "x = 1\n",
            "big.py": "x = 1\n" * 100,
            "bin.py": b"x = 1\0\0",
            "node_modules/dep/index.js": "module.exports = 1;\n",
            "api_pb2.py": "x = 1\n",
            "gen.go": "// Code generated by protoc-gen-go. DO NOT EDIT.\npackage x\n",
            "app.min.js": "var a=1;\n",
            "packed.js": "var a=1;" * 400 + "\n",
        },
    )
    files, skipped = walk(tmp_path, max_file_size=300)
    assert files == ["ok.py"]
    assert skipped == {
        "big.py": "too_large",
        "bin.py": "binary",
        "node_modules/dep/index.js": "vendored",
        "api_pb2.py": "generated",
        "gen.go": "generated",
        "app.min.js": "generated",
        "packed.js": "too_large",
    }
    kept, _ = walk(tmp_path, max_file_size=10_000, include_generated=True)
    assert "node_modules/dep/index.js" in kept
    assert "gen.go" in kept
    _, later = walk(tmp_path, max_file_size=10_000)
    assert later["packed.js"] == "minified"


def test_walk_never_follows_symlinks_or_enters_nested_repos(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    write(outside, {"secret.py": "x = 1\n"})
    repo = tmp_path / "repo"
    write(
        repo,
        {
            "a.py": "",
            "sub/.git/HEAD": "ref: refs/heads/main\n",
            "sub/inner.py": "",
            ".siblint/cache.py": "",
            ".git/hooks/x.py": "",
        },
    )
    os.symlink(outside, repo / "linked_dir")
    os.symlink(outside / "secret.py", repo / "linked.py")
    files, skipped = walk(repo)
    assert files == ["a.py"]
    assert skipped == {}


def test_walk_reports_unreadable_directory(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("permission bits do not bind root")
    write(tmp_path, {"a.py": "", "locked/b.py": ""})
    (tmp_path / "locked").chmod(0)
    try:
        files, skipped = walk(tmp_path)
    finally:
        (tmp_path / "locked").chmod(0o755)
    assert files == ["a.py"]
    assert skipped == {"locked": "unreadable"}


def test_walk_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(OSError, match="nope"):
        iter_source_files(tmp_path / "nope")


# -- generated code ----------------------------------------------------------

GENERATED = [
    ("pkg/api_pb2.py", b"", "generated"),
    ("pkg/API_PB2.PY", b"", "generated"),
    ("x/zz_generated.deepcopy.go", b"", "generated"),
    ("x/types.pb.go", b"", "generated"),
    ("x/a.go", b"// Code generated by stringer; DO NOT EDIT.\npackage x\n", "generated"),
    ("x/a.py", b"# This file is generated by tool X.\n", "generated"),
    ("x/a.ts", b"/**\n * @generated SignedSource<<abc>>\n */\n", "generated"),
    ("x/a.py", b"# Generated by Django 4.2\nfrom django.db import migrations\n", None),
    ("x/a.py", b"# Generated by make. Do not edit.\n", "generated"),
    ("x/a.py", b"NOTE = 'this file is generated'\n", None),  # not in a comment
    ("x/a.py", b"\n" * 20 + b"# @generated\n", None),  # too far down
    ("vendor/x/a.go", b"package a\n", "vendored"),
    ("a/third_party/b.py", b"", "vendored"),
    ("vendor.py", b"", None),  # a file, not a directory
    ("dist/app.js", b"", "vendored"),
    ("src/app.js", b"var a = 1;\n", None),
    ("src/app.js", b"x" * 1500 + b"\n", "minified"),
    ("src/generated.rs", b"fn main() {}\n", None),
    ("src/color_string.go", b"package x\n", None),
]


@pytest.mark.parametrize(("path", "head", "expected"), GENERATED)
def test_classify_generated(path: str, head: bytes, expected: str | None) -> None:
    assert classify_generated(path, head) == expected


def test_is_binary() -> None:
    assert is_binary(b"abc\0def")
    assert not is_binary("caf\u00e9 \u4e2d\u6587\n".encode())
    assert not is_binary(b"")


# -- differential test against git -------------------------------------------

_NAMES = ["a", "b", "ab", "abc", "x.py", "y.py", "a.py", "build", "gen", "k.log", "z"]
_PATH = st.lists(st.sampled_from(_NAMES), min_size=1, max_size=3).map("/".join)
_GLOB = st.sampled_from(
    ["*", "*.py", "a*", "?", "??", "[ab]", "[!a]*", "a", "b", "ab", "build", "gen", "x.py", "z"]
)
_PATTERN = st.builds(
    lambda neg, lead, parts, trail: (
        ("!" if neg else "") + ("/" if lead else "") + "/".join(parts) + ("/" if trail else "")
    ),
    st.booleans(),
    st.booleans(),
    st.lists(st.one_of(_GLOB, st.just("**")), min_size=1, max_size=3),
    st.booleans(),
)
_IGNORE_FILE = st.lists(_PATTERN, min_size=1, max_size=4).map(lambda ls: "\n".join(ls) + "\n")
_TREE = st.fixed_dictionaries(
    {
        "files": st.lists(_PATH, min_size=1, max_size=10, unique=True),
        "root_ignore": _IGNORE_FILE,
        "sub_ignores": st.dictionaries(st.sampled_from(["a", "b", "build", "a/b"]), _IGNORE_FILE,
                                       max_size=2),
    }
)  # fmt: skip


def _git_view(root: Path) -> list[str]:
    out = subprocess.run(
        ["git", "-c", "core.excludesFile=/dev/null", "-C", str(root), "ls-files", "-z",
         "--others", "--exclude-standard"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip
    return sorted(p.decode() for p in out.split(b"\0") if p)


@settings(
    max_examples=150,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(_TREE)
def test_walk_agrees_with_git_ls_files(tmp_path_factory: pytest.TempPathFactory, tree) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path_factory.mktemp("tree")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    made: set[str] = set()
    for path in tree["files"]:
        target = root / path
        # a path may be both a file and a directory in the draw: first use wins
        if any((root / p).is_file() for p in _prefixes(path)) or target.is_dir():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n")
        made.add(path)
    (root / ".gitignore").write_text(tree["root_ignore"])
    for directory, text in tree["sub_ignores"].items():
        if (root / directory).is_dir():
            (root / directory / ".gitignore").write_text(text)
    files, _ = iter_source_files(
        root, WalkOptions(include_generated=True), supported=lambda p: True
    )
    assert sorted(f.path for f in files) == _git_view(root)


def _prefixes(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]
