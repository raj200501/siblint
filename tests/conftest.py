from __future__ import annotations

import random
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import settings

RepoFactory = Callable[[dict[str, str]], Path]

# Left to itself, Hypothesis draws new examples on every run, except where it
# detects a CI service: there it derives them from the source of each test.
# The same `pytest` then tested different inputs on a laptop and in CI, and a
# property could fail in one and never in the other.
#
# "deterministic" (the default here) derives the examples everywhere, so that
# a plain `pytest` passes or fails the same way for everyone.  "random" draws
# new examples; the seed is printed at the end of the run and repeats it:
#
#     pytest -m hypothesis --hypothesis-profile=random
#     pytest -m hypothesis --hypothesis-seed=N
#
# Neither profile keeps an example database: a run depends on the code and
# the seed, not on what an earlier run left in `.hypothesis/`.
settings.register_profile(
    "deterministic", derandomize=True, database=None, deadline=None, print_blob=True
)
settings.register_profile(
    "random", derandomize=False, database=None, deadline=None, print_blob=True
)
settings.load_profile("deterministic")

_SEED_NOTE = pytest.StashKey[str]()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Pick the profile and the seed before Hypothesis's own plugin reads them."""
    profile = config.getoption("--hypothesis-profile")
    seed = config.getoption("--hypothesis-seed")
    if seed is not None and profile is None:
        # A seed means nothing to derived examples: asking for one asks for "random".
        config.option.hypothesis_profile = profile = "random"
    if profile != "random":
        return
    if seed is None:
        config.option.hypothesis_seed = seed = str(random.SystemRandom().randrange(2**32))
    config.stash[_SEED_NOTE] = (
        f"hypothesis: profile 'random', seed {seed}"
        f" (repeat with: pytest -m hypothesis --hypothesis-seed={seed})"
    )


def pytest_report_header(config: pytest.Config) -> str | None:
    return config.stash.get(_SEED_NOTE, None)


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    # The header is not shown with -q; the seed must be in the output either way.
    note = terminalreporter.config.stash.get(_SEED_NOTE, None)
    if note:
        terminalreporter.write_line(note)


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
