"""The benchmark miner (``bench/mine.py``), which is a script and not part of the package."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("siblint_bench_mine", ROOT / "bench" / "mine.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mine = _load()


def test_the_miner_does_not_depend_on_the_tool_it_evaluates() -> None:
    source = (ROOT / "bench" / "mine.py").read_text()
    assert "import siblint" not in source
    assert "from siblint" not in source
    assert "tree_sitter" not in source


@pytest.mark.parametrize(
    ("subject", "body", "reason"),
    [
        ("Fix crash when the list is empty", "", None),
        ("handle empty input correctly", "", None),
        ("Add a progress bar", "", "not-a-fix"),
        ("Fix typo in docstring", "", "noise"),
        ('Revert "Fix crash when the list is empty"', "", "noise"),
        ("Bump version; fix changelog", "", "noise"),
        # subject matter outside the corpus wins over every other reason
        ("Fix XSS in the template helper", "", "excluded-topic"),
        ("Fix crash", "This also closes CVE-2024-0001.", "excluded-topic"),
        ("Add password hashing", "", "excluded-topic"),
        ("fix: escape html in tooltips", "", "excluded-topic"),
        ("Fix TLS handshake retry", "", "excluded-topic"),
        ("Fix protein sequence parser", "", "excluded-topic"),
    ],
)
def test_commit_filter(subject: str, body: str, reason: str | None) -> None:
    assert mine.commit_filter_reason(subject, body) == reason


@pytest.mark.parametrize(
    ("path", "excluded"),
    [
        ("src/parser.py", False),
        ("pkg/titles/render.go", False),
        ("src/auth/session.py", True),
        ("lib/crypto/aes.rs", True),
        ("server/tls.go", True),
        ("web/sanitize.ts", True),
        ("tools/chemistry/bonds.py", True),
        ("core/cookie_jar.js", True),
    ],
)
def test_path_exclusion(path: str, excluded: bool) -> None:
    assert mine.path_is_excluded(path) is excluded


def _texts(source: str, language: str) -> list[tuple[str, str]]:
    return [(t.kind, t.text) for t in mine.tokenize(source, language)]


def test_tokenize_python() -> None:
    assert _texts("x = f(a, 'b')  # note\nreturn None", "python") == [
        ("IDENT", "x"),
        ("OP", "="),
        ("IDENT", "f"),
        ("OP", "("),
        ("IDENT", "a"),
        ("OP", ","),
        ("STRING", "'b'"),
        ("OP", ")"),
        ("OP", "return"),
        ("OP", "None"),
    ]


def test_tokenize_other_languages() -> None:
    js = _texts("const r = /a\\/b/g; x = a / b // c", "javascript")
    assert ("STRING", "/a\\/b/g") in js
    assert ("OP", "/") in js
    assert all(text != "c" for _, text in js)
    rust = _texts("fn f<'a>(x: &'a str) { /* a /* nested */ b */ x }", "rust")
    assert ("IDENT", "'a") in rust
    assert [text for _, text in rust][-2:] == ["x", "}"]
    go = _texts('s := `raw\nstring` + "x"', "go")
    assert ("STRING", "`raw\nstring`") in go


def test_signature_abstracts_names_bound_by_kept_code() -> None:
    def signature(old: str, new: str) -> str:
        deleted, inserted, kept = mine.token_delta(
            mine.tokenize(old, "python"), mine.tokenize(new, "python")
        )
        return mine.render_signature(mine.edit_signature(deleted, inserted, kept))

    first = signature("total = total + price", "total += price")
    second = signature("n = n + step", "n += step")
    assert first == second
    assert first.endswith("=>  +=")
    assert "$1" in first
    assert "total" not in first
    # a different operator is a different edit
    assert signature("n = n - step", "n -= step") != first
    # names that occur nowhere in the kept code stay concrete
    assert "timeout" in signature("run(job)", "run(job, timeout=3)")


DIFF = """\
diff --git a/m.py b/m.py
index 1111111..2222222 100644
--- a/m.py
+++ b/m.py
@@ -1,6 +1,6 @@
 a = 1
-b = 2
+b = 3
+c = 4
 d = 5
 e = 6
 f = 7
-g = 8
@@ -20,2 +20,3 @@ def tail():
 y = 1
+z = 2
 w = 3
"""
BEFORE = "a = 1\nb = 2\nd = 5\ne = 6\nf = 7\ng = 8\n" + "\n" * 13 + "y = 1\nw = 3\n"


def test_parse_diff_into_blocks() -> None:
    diffs, skipped = mine.parse_diff(DIFF.encode())
    assert skipped == 0
    (diff,) = diffs
    assert (diff.path, diff.status) == ("m.py", "modified")
    assert [(b.old_start, b.old_count, b.new_start, b.new_count) for b in diff.blocks] == [
        (2, 1, 2, 2),
        (6, 1, 7, 0),
        (21, 0, 21, 1),
    ]
    assert diff.blocks[0].removed == ("b = 2",)
    assert diff.blocks[0].added == ("b = 3", "c = 4")
    assert diff.blocks[2].before == ("y = 1",)
    assert diff.blocks[2].after == ("w = 3",)


def test_blocks_apply_and_patches_round_trip() -> None:
    (diff,) = mine.parse_diff(DIFF.encode())[0]
    text = BEFORE
    for block in reversed(diff.blocks):  # bottom-up keeps the line numbers valid
        text = mine.apply_block(text, block.old_start, block.old_count, block.removed, block.added)
    assert (
        text == "a = 1\nb = 3\nc = 4\nd = 5\ne = 6\nf = 7\n" + "\n" * 13 + "y = 1\nz = 2\nw = 3\n"
    )
    for block in diff.blocks:
        site = {
            "old_start": block.old_start,
            "old_count": block.old_count,
            "removed": list(block.removed),
            "added": list(block.added),
        }
        patch = mine.site_patch("m.py", BEFORE, site)
        expected = mine.apply_block(
            BEFORE, block.old_start, block.old_count, block.removed, block.added
        )
        assert mine.apply_patch(BEFORE, patch) == expected
    with pytest.raises(mine.PatchError):
        mine.apply_block(BEFORE, 2, 1, ["b = 9"], ["b = 3"])
    with pytest.raises(mine.PatchError):
        mine.apply_patch(BEFORE.replace("d = 5", "d = 6"), mine.build_patch("m.py", BEFORE, text))


def test_locate_prefix_code() -> None:
    block = mine.Block("m.py", 5, 1, 5, 1, ("    x = load(a)",), ("    x = load(a, 1)",), (), ())
    lines = ["def f():", "    x = load(a)", "", "def g():", "  x = load(a)"]
    assert mine.locate_prefix_code(lines[:3], block, []) == (2, 1)
    assert mine.locate_prefix_code(lines[:3], block, [(2, 1)]) == "site-touched-by-first-commit"
    assert mine.locate_prefix_code(["def f():", "    pass"], block, []) == "pre-fix-code-absent"
    assert mine.locate_prefix_code(lines, block, []) == "ambiguous-target"
    assert mine.locate_prefix_code(lines, block, [(5, 1)]) == (2, 1)


MIT = "Permission is hereby granted, free of charge, to any person obtaining a copy of this"
APACHE = "Apache License\nVersion 2.0, January 2004\nTERMS AND CONDITIONS FOR USE, REPRODUCTION"
UNLICENSE = (
    "This is free and unencumbered software released into the public domain.\n"
    "Anyone is free to use this software for any purpose, commercial or non-commercial."
)


def test_license_verification() -> None:
    assert mine.verify_license([("LICENSE", MIT)]) == ("MIT", "")
    assert mine.verify_license([("LICENSE-APACHE", APACHE), ("LICENSE-MIT", MIT)]) == (
        "MIT OR Apache-2.0",
        "",
    )
    assert mine.verify_license([("UNLICENSE", UNLICENSE), ("LICENSE-MIT", MIT)])[0] == (
        "MIT OR Unlicense"
    )
    spdx, problem = mine.verify_license([("COPYING", "GNU GENERAL PUBLIC LICENSE Version 3")])
    assert spdx is None
    assert "gnu general public license" in problem
    spdx, problem = mine.verify_license(
        [("LICENSE", MIT + "\nDocs: Creative Commons Attribution-ShareAlike")]
    )
    assert spdx is None
    assert mine.verify_license([("LICENSE", "see the website")])[0] is None
    # only for non-commercial use is a restriction, unlike the Unlicense's wording
    assert mine.verify_license([("LICENSE", MIT + "\nFor non-commercial use only.")])[0] is None


# -- end to end on a synthetic history --------------------------------------------

LOOPS = """\
def first(items):
    out = []
    for i in range(len(items) - 1):
        out.append(items[i])
    return out


def second(rows):
    seen = []
    for j in range(len(rows) - 1):
        seen.append(rows[j])
    return seen


def third(cells):
    kept = []
    for k in range(len(cells) - 1):
        kept.append(cells[k])
    return kept
"""


def _git(repo: Path, *args: str, date: str = "2024-01-01T00:00:00+00:00") -> None:
    env = {
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(repo),
    }
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        env=env,
    )


@pytest.fixture
def history(tmp_path: Path) -> Path:
    """Three commits: the code, a fix at two of three sites, the follow-up fix."""
    repos = tmp_path / "repos"
    repo = repos / "demo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "LICENSE").write_text(MIT + "\n")
    (repo / "loops.py").write_text(LOOPS)
    (repo / "other.py").write_text("def unrelated():\n    return 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Add loops")
    fixed = LOOPS.replace("range(len(items) - 1)", "range(len(items))")
    fixed = fixed.replace("range(len(rows) - 1)", "range(len(rows))")
    (repo / "loops.py").write_text(fixed)
    _git(
        repo,
        "commit",
        "-q",
        "-am",
        "Fix off-by-one: the last element was dropped",
        date="2024-02-01T00:00:00+00:00",
    )
    (repo / "loops.py").write_text(fixed.replace("range(len(cells) - 1)", "range(len(cells))"))
    _git(
        repo,
        "commit",
        "-q",
        "-am",
        "Fix the same off-by-one in third()",
        date="2024-03-01T00:00:00+00:00",
    )
    return repos


def test_mine_and_freeze_a_synthetic_history(
    history: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = mine.Project("demo", "example/demo", "python", "MIT")
    monkeypatch.setitem(mine.PROJECT_BY_NAME, "demo", project)
    mined = tmp_path / "mined"
    stats = mine.mine_project("demo", history, mined)
    assert (stats["commits_scanned"], stats["cases_A"], stats["cases_B"]) == (3, 1, 1)

    (case_a,) = mine.read_jsonl(mined / "demo.A.jsonl")
    assert [(s["path"], s["old_start"], s["old_count"]) for s in case_a["sites"]] == [
        ("loops.py", 3, 1),
        ("loops.py", 10, 1),
    ]
    assert case_a["signature"] == "- 1  =>  <nothing>"
    (case_b,) = mine.read_jsonl(mined / "demo.B.jsonl")
    assert case_b["target"]["path"] == "loops.py"
    assert case_b["target"]["old_start"] == 17
    assert case_b["days_between"] == 29

    fixtures = tmp_path / "fixtures"
    manifest_path = tmp_path / "manifest.json"
    lines: list[str] = []
    manifest = mine.freeze(
        history, mined, fixtures, manifest_path, projects=[project], log=lines.append
    )
    assert manifest["projects"][0]["license"] == "MIT"
    assert (manifest["projects"][0]["cases_A"], manifest["projects"][0]["cases_B"]) == (1, 1)
    assert (fixtures / "THIRD_PARTY" / "demo" / "LICENSE").read_text() == MIT + "\n"
    frozen = json.loads(next((fixtures / "cases" / "A").glob("*.json")).read_text())
    # the snapshot holds the touched file and its neighbour, addressed by content
    assert sorted(frozen["files"]) == ["loops.py", "other.py"]
    digest = frozen["files"]["loops.py"]
    assert (fixtures / "blobs" / digest[:2] / digest).read_text() == LOOPS
    assert mine.apply_patch(LOOPS, frozen["sites"][0]["patch"]).count("- 1") == 2

    # freezing again changes nothing: the output is a function of its inputs
    before = {p.relative_to(fixtures): p.read_bytes() for p in fixtures.rglob("*") if p.is_file()}
    mine.freeze(history, mined, fixtures, manifest_path, projects=[project], log=lines.append)
    after = {p.relative_to(fixtures): p.read_bytes() for p in fixtures.rglob("*") if p.is_file()}
    assert before == after

    # and siblint's benchmark reads what the miner wrote
    from siblint.bench.corpus import load_cases
    from siblint.bench.run import run_benchmark, summarize

    cases = load_cases(fixtures, "A") + load_cases(fixtures, "B")
    assert [len(c.tasks) for c in cases] == [2, 1]
    runs, _ = run_benchmark(cases, str(fixtures), ["siblint", "grep", "clone"])
    summary = summarize(cases, runs, ["siblint", "grep", "clone"])
    assert summary["systems"]["siblint"]["recall@1"] == 1.0
    assert summary["systems"]["siblint"]["mrr"] == 1.0


def test_excluded_commits_are_never_mined(
    history: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = history / "demo"
    text = (
        (repo / "loops.py")
        .read_text()
        .replace("out.append", "out.insert")
        .replace("seen.append", "seen.insert")
    )
    (repo / "loops.py").write_text(text)
    _git(
        repo,
        "commit",
        "-q",
        "-am",
        "Fix injection vulnerability in two loops",
        date="2024-04-01T00:00:00+00:00",
    )
    monkeypatch.setitem(
        mine.PROJECT_BY_NAME, "demo", mine.Project("demo", "example/demo", "python", "MIT")
    )
    stats = mine.mine_project("demo", history, tmp_path / "mined")
    assert stats["commit_drops"]["excluded-topic"] == 1
    assert stats["cases_A"] == 1  # still only the off-by-one fix
