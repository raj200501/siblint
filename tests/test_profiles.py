"""The Hypothesis profiles of ``conftest.py``: what a plain ``pytest`` tests."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

_SHOW = "SIBLINT_TEST_SHOW_EXAMPLES"


@settings(max_examples=5)
@given(st.integers(0, 10**9))
def test_draws(pytestconfig: pytest.Config, value: int) -> None:
    """Settings on a test keep the rest of the profile.  Also the probe that
    the test below runs in a process of its own."""
    randomized = pytestconfig.getoption("--hypothesis-profile") == "random"
    current = settings()
    assert current.max_examples == 5
    assert current.derandomize is not randomized
    assert current.database is None
    if os.environ.get(_SHOW):
        print(f"example {value}")


def _examples(*options: str) -> list[str]:
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", *options]
        + [f"{Path(__file__).name}::test_draws"],
        cwd=Path(__file__).parent,
        env={**os.environ, _SHOW: "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    if options:
        assert f"seed {options[0].partition('=')[2]}" in run.stdout
    return re.findall(r"^example (\d+)$", run.stdout, re.M)


def test_a_plain_run_repeats_itself_and_a_seed_draws_other_examples() -> None:
    """Left to itself Hypothesis derives its examples only where it detects a
    CI service, so `pytest` tested other inputs on a laptop than in CI."""
    plain = _examples()
    assert len(plain) == 5
    assert plain == _examples()
    seeded = _examples("--hypothesis-seed=1")
    assert seeded == _examples("--hypothesis-seed=1")
    assert seeded != plain
    assert seeded != _examples("--hypothesis-seed=2")
