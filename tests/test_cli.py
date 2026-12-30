from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import RepoFactory, edit, git
from siblint.cli import main

FILES = {
    "store.py": ("def drop(d, k):\n    del d[k]\n\n\ndef evict(cache, key):\n    del cache[key]\n"),
    "pkg/other.py": "def forget(seen, name):\n    del seen[name]\n",
}


@pytest.fixture
def repo(make_repo: RepoFactory) -> Path:
    r = make_repo(FILES)
    edit(r, "store.py", "del d[k]", "d.pop(k, None)")
    return r


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "siblint", *args], capture_output=True, text=True, check=False
    )


def test_exit_codes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", "--repo", str(repo)]) == 1
    assert main(["check", "--repo", str(repo), "--min-confidence", "1"]) == 0
    capsys.readouterr()
    assert main(["check", "--repo", str(repo), "--base", "no-such-ref"]) == 2
    assert "siblint: error:" in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        main(["check", "--format", "xml"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2


def test_module_entry_point_and_text_output(repo: Path) -> None:
    proc = run("check", "--repo", str(repo))
    assert proc.returncode == 1
    assert "store.py:6:5" in proc.stdout
    assert "+    cache.pop(key, None)" in proc.stdout
    assert "2 candidates" in proc.stdout
    assert run("--version").stdout.startswith("siblint ")


def test_json_output_follows_schema(repo: Path) -> None:
    proc = run("check", "--repo", str(repo), "--format", "json")
    assert proc.returncode == 1
    doc = json.loads(proc.stdout)
    assert doc["schema_version"] == "1.0"
    assert [c["location"]["path"] for c in doc["candidates"]] == ["store.py", "pkg/other.py"]
    cand = doc["candidates"][0]
    assert set(cand) >= {"id", "analysis", "location", "snippet", "confidence", "seed", "patch"}
    schema_path = (
        Path(__file__).parent.parent / "docs" / "schema" / "siblint-report-1.0.schema.json"
    )
    if schema_path.exists():
        schema = json.loads(schema_path.read_text())
        assert set(schema["required"]) <= set(doc)


def test_sarif_and_github_formats(repo: Path) -> None:
    sarif = json.loads(run("check", "--repo", str(repo), "--format", "sarif").stdout)
    assert sarif["version"] == "2.1.0"
    results = sarif["runs"][0]["results"]
    assert len(results) == 2
    assert results[0]["locations"][0]["physicalLocation"]["region"]["startLine"] == 6
    gh = run("check", "--repo", str(repo), "--format", "github").stdout
    assert gh.count("::warning ") + gh.count("::notice ") + gh.count("::error ") == 2
    assert "file=store.py,line=6" in gh


def test_patch_from_file_and_stdin(repo: Path, tmp_path: Path) -> None:
    patch = git(repo, "diff")
    patch_file = tmp_path / "fix.patch"
    patch_file.write_text(patch)
    by_file = run("check", "--repo", str(repo), "--patch", str(patch_file), "--format", "json")
    assert by_file.returncode == 1
    proc = subprocess.run(
        [sys.executable, "-m", "siblint", "check", "--repo", str(repo), "--patch", "-",
         "--format", "json"],
        input=patch, capture_output=True, text=True, check=False,
    )  # fmt: skip
    ids = [c["id"] for c in json.loads(by_file.stdout)["candidates"]]
    assert [c["id"] for c in json.loads(proc.stdout)["candidates"]] == ids


def test_explain_and_apply(repo: Path) -> None:
    doc = json.loads(run("check", "--repo", str(repo), "--format", "json").stdout)
    ids = [c["id"] for c in doc["candidates"]]
    explained = run("explain", ids[0], "--repo", str(repo))
    assert explained.returncode == 0
    assert ids[0] in explained.stdout
    assert "del $1[$2]" in explained.stdout
    assert run("explain", "SIB-000000000000", "--repo", str(repo)).returncode == 2
    dry = run("apply", ids[0], "--repo", str(repo), "--dry-run")
    assert dry.returncode == 0
    assert "+    cache.pop(key, None)" in dry.stdout
    assert "del cache[key]" in (repo / "store.py").read_text()
    applied = run("apply", *ids, "--repo", str(repo))
    assert applied.returncode == 0, applied.stderr
    assert "cache.pop(key, None)" in (repo / "store.py").read_text()
    assert "seen.pop(name, None)" in (repo / "pkg/other.py").read_text()
    # nothing left to report once every sibling is fixed
    assert run("check", "--repo", str(repo)).returncode == 0


def test_write_baseline_then_clean(repo: Path) -> None:
    baseline = repo / ".siblint-baseline.json"
    proc = run("check", "--repo", str(repo), "--write-baseline", str(baseline))
    assert proc.returncode == 0
    assert len(json.loads(baseline.read_text())["ignored"]) == 2
    assert run("check", "--repo", str(repo)).returncode == 0


def test_index_command(repo: Path) -> None:
    proc = run("index", "--repo", str(repo))
    assert proc.returncode == 0, proc.stderr
    assert "indexed 2 file(s)" in proc.stdout
    assert (repo / ".siblint" / "index.sqlite").exists()
    again = run("index", "--repo", str(repo))
    assert "0 parsed, 2 unchanged" in again.stdout
    # the index directory ignores itself, so it never shows up in git status
    assert ".siblint" not in git(repo, "status", "--porcelain")


def test_baseline_that_cannot_be_used_is_an_error(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A baseline hides findings.  One that is named but missing, or present
    but not a baseline, must not be skipped in silence."""
    assert main(["check", "--repo", str(repo), "--baseline", str(repo / "nope.json")]) == 2
    assert "nope.json" in capsys.readouterr().err
    default = repo / ".siblint-baseline.json"
    for content in ("{not json", "[]", '{"ignored": "SIB-1"}', '{"ignored": [1]}'):
        default.write_text(content)
        assert main(["check", "--repo", str(repo)]) == 2, content
        assert ".siblint-baseline.json" in capsys.readouterr().err
    default.write_text('{"version": 1, "ignored": []}')
    assert main(["check", "--repo", str(repo)]) == 1
    default.unlink()
    assert main(["check", "--repo", str(repo)]) == 1  # no default baseline is fine


@pytest.mark.parametrize(
    "args",
    [
        ["--min-confidence", "2"],
        ["--min-confidence", "50"],
        ["--min-confidence", "-0.1"],
        ["--min-confidence", "nan"],
        ["--min-confidence", "high"],
        ["--max-candidates", "-1"],
        ["--max-candidates", "1.5"],
        ["--ring", "-1"],
    ],
)
def test_a_threshold_or_limit_that_cannot_mean_anything_is_a_usage_error(
    repo: Path, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    """``--min-confidence 50`` used to be accepted and to report nothing, so a
    check configured in percent passed whatever the diff was."""
    with pytest.raises(SystemExit) as exc:
        main(["check", "--repo", str(repo), *args])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert f"argument {args[0]}" in err
    assert args[1] in err


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--min-confidence", "0"], 1),
        (["--min-confidence", "0.5"], 0),
        (["--min-confidence", "1"], 0),
        (["--max-candidates", "0"], 1),
        (["--max-candidates", "1"], 1),
        (["--ring", "0"], 0),
    ],
)
def test_the_ends_of_the_valid_ranges_are_accepted(
    repo: Path, capsys: pytest.CaptureFixture[str], args: list[str], code: int
) -> None:
    assert main(["check", "--repo", str(repo), *args]) == code
    capsys.readouterr()


def test_a_patch_file_without_a_diff_is_an_error(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    page = tmp_path / "page.html"
    page.write_text("<html><body>Not Found</body></html>\n")
    assert main(["check", "--repo", str(repo), "--patch", str(page)]) == 2
    assert "no unified diff" in capsys.readouterr().err
    empty = tmp_path / "empty.patch"
    empty.write_text("")
    assert main(["check", "--repo", str(repo), "--patch", str(empty)]) == 0
    capsys.readouterr()
