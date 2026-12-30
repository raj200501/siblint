"""The on-disk index: it may only rule out files that cannot match, it is
refreshed incrementally by content, and a check works without it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import siblint
from conftest import RepoFactory, edit, git
from siblint import Config, search
from siblint.search import Corpus

FIXTURES = Path(__file__).resolve().parent.parent / "bench" / "fixtures"

FILES = {f"pkg/m{i}.py": f"def f{i}(d, k):\n    del d[k]\n    return {i}\n" for i in range(6)}


def _summary(report: siblint.Report) -> list[tuple[object, ...]]:
    return [
        (c.id, c.analysis, c.location.path, c.location.start_line, c.confidence, c.patch)
        for c in report.candidates
    ]


def _refresh(repo: Path, index_dir: Path) -> tuple[int, int, dict[str, int]]:
    """Open (or build) the index for ``repo``: files parsed, files reused, table sizes."""
    corpus = Corpus(str(repo), Config(index_dir=str(index_dir)), force_index=True)
    assert corpus.index is not None
    try:
        return corpus.index.parsed, corpus.index.reused, corpus.index.counts()
    finally:
        corpus.index.close()


@pytest.mark.parametrize("bench", ["A", "B"])
def test_the_index_never_loses_a_candidate(
    bench: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On real cases the report with the index equals the report of a full
    scan, candidate for candidate, and the index does rule files out."""
    from siblint.bench.corpus import load_cases, materialize

    monkeypatch.setattr(search, "INDEX_MIN_FILES", 0)  # the snapshots are small
    cases = load_cases(FIXTURES, bench)[3 :: 24 if bench == "A" else 11]
    assert len(cases) >= 7
    spared = 0
    for n, case in enumerate(cases):
        repo = tmp_path / f"case{n}"
        materialize(case, FIXTURES, repo)
        for k, task in enumerate(case.tasks):
            scanned = siblint.run(repo, task.patch, config=Config(use_index=False))
            indexed = siblint.run(
                repo, task.patch, config=Config(index_dir=str(tmp_path / f"index{n}"))
            )
            assert scanned.stats["indexed"] == 0
            assert indexed.stats["indexed"] == 1
            assert _summary(indexed) == _summary(scanned), (case.id, k)
            assert indexed.stats["raw_matches"] == scanned.stats["raw_matches"], (case.id, k)
            spared += int(scanned.stats["files_parsed"] - indexed.stats["files_parsed"])
    assert spared > 0


def test_refresh_follows_content_not_timestamps(make_repo: RepoFactory, tmp_path: Path) -> None:
    repo = make_repo({**FILES, "pkg/copy.py": FILES["pkg/m0.py"]})
    index = tmp_path / "index"

    # Seven files, six contents: the copy shares a blob.
    parsed, reused, counts = _refresh(repo, index)
    assert (parsed, reused) == (6, 1)
    assert (counts["files"], counts["blobs"]) == (7, 6)

    # Nothing changed: nothing is read.
    assert _refresh(repo, index)[:2] == (0, 7)

    # New timestamps, same bytes, as after a fresh clone with a restored
    # index directory: every file is hashed, none is parsed.
    for name in [*FILES, "pkg/copy.py"]:
        os.utime(repo / name, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    assert _refresh(repo, index)[:2] == (0, 7)

    # One file edited: one file parsed, and the blob it had is dropped.
    edit(repo, "pkg/m3.py", "return 3", "return 33")
    parsed, reused, after_edit = _refresh(repo, index)
    assert (parsed, reused) == (1, 6)
    assert (after_edit["files"], after_edit["blobs"]) == (7, 6)

    # A rename keeps the content: nothing to parse.
    os.rename(repo / "pkg/m4.py", repo / "pkg/moved.py")
    parsed, reused, after_rename = _refresh(repo, index)
    assert (parsed, reused) == (0, 7)
    assert (after_rename["files"], after_rename["blobs"]) == (7, 6)

    # A deleted file leaves no row and no blob behind.
    (repo / "pkg/m5.py").unlink()
    parsed, reused, after_delete = _refresh(repo, index)
    assert (parsed, reused) == (0, 6)
    assert (after_delete["files"], after_delete["blobs"]) == (6, 5)
    assert after_delete["postings"] < after_rename["postings"]


def test_the_index_directory_ignores_itself(make_repo: RepoFactory) -> None:
    repo = make_repo(FILES)
    corpus = Corpus(str(repo), Config(), force_index=True)
    assert corpus.index is not None
    corpus.index.close()
    assert (repo / ".siblint" / "index.sqlite").exists()
    assert (repo / ".siblint" / ".gitignore").read_text() == "*\n"
    assert git(repo, "status", "--porcelain") == ""


def _fixed(make_repo: RepoFactory) -> Path:
    repo = make_repo(FILES)
    edit(repo, "pkg/m0.py", "    del d[k]\n", "    d.pop(k, None)\n")
    return repo


def test_a_check_scans_when_the_index_directory_cannot_be_used(
    make_repo: RepoFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(search, "INDEX_MIN_FILES", 0)
    repo = _fixed(make_repo)
    blocker = tmp_path / "a-file-not-a-directory"
    blocker.write_text("in the way\n")
    report = siblint.run(repo, config=Config(index_dir=str(blocker)))
    assert report.stats["indexed"] == 0
    assert len(report.candidates) == 5
    assert _summary(report) == _summary(siblint.run(repo, config=Config(use_index=False)))
    assert blocker.read_text() == "in the way\n"


def test_an_unreadable_index_file_is_rebuilt(
    make_repo: RepoFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index is a cache.  One that is not a database (a truncated download
    of a CI cache, a file from another tool) is replaced, not left to switch
    the index off for good."""
    monkeypatch.setattr(search, "INDEX_MIN_FILES", 0)
    repo = _fixed(make_repo)
    index = tmp_path / "index"
    index.mkdir()
    (index / "index.sqlite").write_bytes(b"this is not a database\n" * 200)

    report = siblint.run(repo, config=Config(index_dir=str(index)))
    assert report.stats["indexed"] == 1
    assert report.stats["index_files_parsed"] == 6
    assert _summary(report) == _summary(siblint.run(repo, config=Config(use_index=False)))

    again = siblint.run(repo, config=Config(index_dir=str(index)))
    assert again.stats["indexed"] == 1
    assert again.stats["index_files_parsed"] == 0
    assert _summary(again) == _summary(report)


def test_the_index_command_replaces_an_unreadable_index(
    make_repo: RepoFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    from siblint.cli import main

    repo = make_repo(FILES)
    state = repo / ".siblint"
    state.mkdir()
    (state / "index.sqlite").write_bytes(b"\0" * 4096 + b"not a database")
    assert main(["index", "--repo", str(repo)]) == 0
    assert "indexed 6 file(s)" in capsys.readouterr().out
    assert main(["index", "--repo", str(repo)]) == 0
    assert "(0 parsed, 6 unchanged" in capsys.readouterr().out
