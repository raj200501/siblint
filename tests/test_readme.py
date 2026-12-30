"""The README shows only what commands in the repository produce."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import siblint
from conftest import RepoFactory, edit
from siblint.bench import perf, readme
from siblint.bench.run import render_markdown
from siblint.cli import main

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")
RESULTS = json.loads((ROOT / "bench" / "results.json").read_text())
PERF = json.loads((ROOT / "bench" / "perf.json").read_text())
CALIBRATION = json.loads((ROOT / "bench" / "calibration.json").read_text())
CASE = "B-vuecore-862edfd91a-287bd99994-1"


def test_generated_tables_are_current() -> None:
    """``siblint bench readme`` would change nothing."""
    generated = readme.blocks(RESULTS, PERF, CALIBRATION)
    assert readme.sync(README, generated) == README, "run `siblint bench readme`"
    used = set(re.findall(r"<!-- generated:([a-z0-9-]+) -->", README))
    assert {"environment", "benchmark-a", "benchmark-b", "perf-index", "perf-check"} <= used
    assert {"calibration-reliability", "calibration-sweep"} <= used
    assert used <= set(generated)


def test_result_files_are_rendered_from_their_json() -> None:
    assert (ROOT / "bench" / "RESULTS.md").read_text() == render_markdown(RESULTS)
    assert (ROOT / "bench" / "PERF.md").read_text() == perf.render_markdown(PERF)


def test_sync_replaces_only_marked_blocks() -> None:
    text = "intro\n<!-- generated:x -->\nold\nrows\n<!-- /generated:x -->\noutro\n"
    assert readme.sync(text, {"x": "new"}) == (
        "intro\n<!-- generated:x -->\nnew\n<!-- /generated:x -->\noutro\n"
    )
    assert readme.sync("no markers\n", {"x": "new"}) == "no markers\n"
    with pytest.raises(readme.ReadmeError, match="'y'"):
        readme.sync("<!-- generated:y -->\n<!-- /generated:y -->\n", {"x": "new"})


def test_readme_command_checks_and_updates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = tmp_path / "README.md"
    stale.write_text(
        re.sub(r"(<!-- generated:benchmark-a -->\n).*?(<!-- /)", r"\1\2", README, flags=re.S)
    )
    argv = [
        "bench",
        "readme",
        "--readme",
        str(stale),
        "--json",
        str(ROOT / "bench" / "results.json"),
        "--perf",
        str(ROOT / "bench" / "perf.json"),
        "--calibration",
        str(ROOT / "bench" / "calibration.json"),
    ]
    assert main([*argv, "--check"]) == 1
    assert stale.read_text() != README
    assert main(argv) == 0
    assert stale.read_text() == README
    assert main([*argv, "--check"]) == 0
    assert "up to date" in capsys.readouterr().out


def test_prose_counts_match_the_results() -> None:
    a, b = RESULTS["benchmarks"]["A"], RESULTS["benchmarks"]["B"]
    assert f"{a['cases']} cases, {a['tasks']} seeded runs." in README
    assert f"{b['cases']} cases, one site each." in README
    projects = set(a["projects"]) | set(b["projects"])
    assert f"history of {len(projects)} permissively licensed projects" in README
    manifest = json.loads((ROOT / "bench" / "manifest.json").read_text())
    assert len(manifest["projects"]) == len(projects)


def test_parity_confidence_note_is_what_the_calibration_data_says() -> None:
    data = json.loads((ROOT / "bench" / "calibration.json").read_text())
    scale = data["parity_scale"]
    before = data["parity"]["before"]
    top = before["bins"][-1]  # hand-set score from 0.9 to 1.0
    hits = round(top["observed"] * top["n"])
    flat = " ".join(README.split())
    # full key overlap scores 0.9, and 0.05 more in the file of the change
    assert (
        f"is therefore reported at {0.9 * scale:.2f}, or {0.95 * scale:.2f} in the file of "
        "the change"
    ) in flat
    assert (
        f"Of the {before['n']} parity candidates on the benchmark, {top['n']} have a "
        "hand-set score of 0.9 or more, which takes full or nearly full key overlap, and "
        f"{hits} of them ({100 * hits / top['n']:.1f}%) are sites the fix changed."
    ) in flat
    assert f"The parity figure rests on {data['parity_cases']} cases" in flat


def _fold(text: str, width: int = 88) -> str:
    """Break longer lines at a space; what follows hangs four columns in.

    GitHub cuts a code block off at about this width, and the report has
    lines of several hundred characters (a path, the list of bindings)."""
    lines = []
    for line in text.split("\n"):
        lead = len(line) - len(line.lstrip(" "))
        hang = " " * (lead + 4)
        while len(line) > width:
            cut = line.rfind(" ", lead + 1, width + 1)
            if cut <= lead:
                break
            lines.append(line[:cut].rstrip(" "))
            line = hang + line[cut:].lstrip(" ")
            lead = len(hang)
        lines.append(line)
    return "\n".join(lines)


def test_fold_breaks_at_spaces_and_keeps_short_lines() -> None:
    assert _fold("a b\n  c") == "a b\n  c"
    assert _fold("  aaa bbb ccc ddd", width=10) == "  aaa bbb\n      ccc\n      ddd"
    assert _fold("x" * 20, width=10) == "x" * 20


def test_code_blocks_fit_the_page() -> None:
    """Apart from the diagram source, which is drawn and not shown."""
    fence = ""
    for number, line in enumerate(README.split("\n"), 1):
        if line.startswith("```"):
            fence = "" if fence else line
        elif fence and fence != "```mermaid":
            assert len(line) <= 88, f"README.md:{number} is {len(line)} characters wide"


def test_quickstart_output_is_what_the_commands_print(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert f"siblint bench case {CASE} --to /tmp/vue-case\n" in README
    assert "siblint check --repo /tmp/vue-case --patch /tmp/vue-case/seed.patch\n" in README
    shown = re.search(
        r"<!-- output:quickstart -->\n```text\n(.*?)```\n<!-- /output:quickstart -->", README, re.S
    )
    assert shown is not None
    dest = tmp_path / "vue-case"
    fixtures = str(ROOT / "bench" / "fixtures")
    assert main(["bench", "case", CASE, "--to", str(dest), "--fixtures", fixtures]) == 0
    capsys.readouterr()
    assert main(["check", "--repo", str(dest), "--patch", str(dest / "seed.patch")]) == 1
    assert _fold(capsys.readouterr().out) == shown.group(1)


def test_python_example_runs_as_written(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Python API example, with only the repository path filled in."""
    blocks = re.findall(r"```python\n(.*?)```", README, re.S)
    assert len(blocks) == 1
    code = blocks[0]
    assert '"path/to/repo"' in code
    repo = make_repo(
        {
            "store.py": (
                "def drop(d, k):\n    del d[k]\n\n\ndef evict(cache, key):\n    del cache[key]\n"
            ),
        }
    )
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")
    exec(compile(code.replace('"path/to/repo"', repr(str(repo))), "README.md", "exec"), {})
    printed = capsys.readouterr().out
    (candidate,) = siblint.check(repo)
    head = f"{candidate.id} store.py {candidate.location.start_line} "
    assert printed.startswith(head + f"{round(candidate.confidence, 2)}\n")
    assert candidate.patch is not None
    assert printed.endswith(candidate.patch + "\n")
    assert "+    cache.pop(key, None)" in printed


def test_readme_names_files_that_exist() -> None:
    for path in sorted(set(re.findall(r"`((?:src|docs|bench|examples|tests)/[\w./-]+)`", README))):
        if "<" in path or path.startswith("bench/.cache"):
            continue
        assert (ROOT / path).exists(), path
    for link in re.findall(r"\]\(((?!https?://|#)[^)]+)\)", README):
        assert (ROOT / link).exists(), link
