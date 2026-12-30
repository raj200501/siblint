from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

RepoFactory = Callable[[dict[str, str]], Path]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def make_repo(tmp_path: Path) -> RepoFactory:
    """Create a committed git repository from a mapping of path -> content."""

    def build(files: dict[str, str]) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        for name, content in files.items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode())
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        return repo

    return build


def edit(repo: Path, name: str, old: str, new: str) -> None:
    target = repo / name
    text = target.read_bytes().decode()
    assert old in text, old
    target.write_bytes(text.replace(old, new, 1).encode())
