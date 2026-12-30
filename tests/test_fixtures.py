"""Invariants of the frozen benchmark fixtures under ``bench/fixtures``."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from siblint import diffio
from siblint.bench.corpus import gold_of, load_cases, materialize

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "bench" / "fixtures"
MANIFEST = json.loads((ROOT / "bench" / "manifest.json").read_text())


def _miner() -> ModuleType:
    name = "siblint_bench_mine"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "bench" / "mine.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _raw(bench: str) -> list[dict[str, object]]:
    return [
        json.loads(path.read_text()) for path in sorted((FIXTURES / "cases" / bench).glob("*.json"))
    ]


def test_manifest_matches_the_case_files() -> None:
    for bench in ("A", "B"):
        counted: dict[str, int] = {}
        for case in _raw(bench):
            counted[str(case["project"])] = counted.get(str(case["project"]), 0) + 1
        listed = {
            p["name"]: p[f"cases_{bench}"] for p in MANIFEST["projects"] if p[f"cases_{bench}"]
        }
        assert counted == listed


def test_corpus_spans_enough_projects_and_all_four_languages() -> None:
    projects = {p["name"] for p in MANIFEST["projects"] if p["cases_A"]}
    assert len(projects) >= 12
    languages = {str(case["language"]) for case in _raw("A")}
    assert {"python", "go", "rust"} <= languages
    assert languages & {"javascript", "typescript"}
    for project in MANIFEST["projects"]:
        assert project["url"].startswith("https://github.com/")
        assert len(project["head"]) == 40
        assert all(len(sha) == 40 for sha in project["commits"])
        notices = FIXTURES / "THIRD_PARTY" / project["name"]
        assert any(notices.iterdir()), f"no license notice for {project['name']}"


def test_every_blob_is_named_by_its_content() -> None:
    blobs = [p for p in (FIXTURES / "blobs").rglob("*") if p.is_file()]
    assert blobs
    for path in blobs:
        assert hashlib.sha256(path.read_bytes()).hexdigest() == path.name
        assert path.parent.name == path.name[:2]
    used = {
        digest for bench in ("A", "B") for case in _raw(bench) for digest in case["files"].values()
    }  # type: ignore[union-attr]
    assert used == {p.name for p in blobs}


def test_corpus_exclusion_holds_for_everything_frozen() -> None:
    """No frozen commit message or path is about the excluded subject matter."""
    mine = _miner()
    for bench in ("A", "B"):
        for case in _raw(bench):
            subjects = case.get("subjects") or {"only": case["subject"]}
            for subject in subjects.values():  # type: ignore[union-attr]
                assert mine.EXCLUDED_TOPIC_RE.search(subject) is None, case["id"]
            for path in case["files"]:  # type: ignore[union-attr]
                assert not mine.path_is_excluded(path), (case["id"], path)


@pytest.mark.parametrize("bench", ["A", "B"])
def test_seed_patches_apply_and_gold_sites_exist(bench: str, tmp_path: Path) -> None:
    """Every task can be run: its seed applies to the snapshot, forwards, and
    its gold sites are lines of the snapshot."""
    raw_by_id = {str(case["id"]): case for case in _raw(bench)}
    for number, case in enumerate(load_cases(FIXTURES, bench)):
        repo = tmp_path / str(number)
        materialize(case, FIXTURES, repo)
        raw = raw_by_id[case.id]
        for task in case.tasks:
            changes, _ = diffio.changes_from_patch(repo, task.patch)
            assert changes, case.id
            assert all(change.disk_side == "before" for change in changes), case.id
            for gold in task.golds:
                lines = (repo / gold.path).read_bytes().split(b"\n")
                assert 1 <= gold.first <= gold.last <= len(lines), case.id
        sites = raw["sites"] if bench == "A" else [raw["target"]]
        for site in sites:  # type: ignore[union-attr]
            gold = gold_of(site)
            lines = (repo / gold.path).read_text().split("\n")
            start, count = site["old_start"], site["old_count"]
            assert lines[start - 1 : start - 1 + count] == site["removed"], case.id


def test_audit_covers_the_seeded_sample() -> None:
    """bench/AUDIT.md reviews exactly the cases ``bench/mine.py audit`` prints."""
    sample = _miner().audit_sample(FIXTURES)
    assert len(sample) >= 40
    rows = {}
    for line in (ROOT / "bench" / "AUDIT.md").read_text().splitlines():
        if line.startswith(("| A-", "| B-")):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            rows[cells[0]] = cells
    assert sorted(rows) == sorted(case["id"] for case in sample)
    for case in sample:
        cells = rows[case["id"]]
        assert cells[1] == case["language"], case["id"]
        if case["benchmark"] == "A":
            assert int(cells[2]) == len(case["sites"]), case["id"]
        else:
            assert int(cells[2]) == case["days_between"], case["id"]
