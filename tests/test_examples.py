"""The demo under ``examples/`` runs end to end and shows what its README says."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"

needs_shell = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None, reason="needs bash and git"
)


def _environment() -> dict[str, str]:
    """The current environment with this interpreter's ``siblint`` first on the PATH."""
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    return env


@needs_shell
def test_demo_script_runs_offline_in_under_a_minute() -> None:
    started = time.monotonic()
    done = subprocess.run(
        ["bash", str(EXAMPLES / "demo.sh")],
        capture_output=True,
        text=True,
        env=_environment(),
        timeout=120,
        check=False,
    )
    elapsed = time.monotonic() - started
    assert done.returncode == 0, done.stderr
    assert elapsed < 60
    out = done.stdout
    steps = [line for line in out.splitlines() if line.startswith("== ")]
    assert [step[3:5] for step in steps] == ["1.", "2.", "3.", "4.", "5."]

    def section(number: int) -> str:
        start = out.index(steps[number - 1])
        end = out.index(steps[number]) if number < len(steps) else len(out)
        return out[start:end]

    # Step 2: both enumerations that lack the new status, and the three calls
    # that still round the old way.
    check = section(2)
    assert check.count("[parity]") == 2
    assert "this mapping lacks `REFUNDED`" in check
    assert "this match lacks `REFUNDED`" in check
    for line in ("shop/pricing.py:28:", "shop/pricing.py:32:", "shop/refunds.py:11:"):
        assert line in check
    assert "(exit status 1)" in check
    # Step 3: the explanation carries the whole edit, not half of it.
    explain = section(3)
    assert "-    return round(order.subtotal * (1 + TAX_RATE) + shipping(order), 2)" in explain
    assert "+    return money(order.subtotal * (1 + TAX_RATE) + shipping(order))" in explain
    # Step 4: applied, and the applied site is no longer reported.
    applied = section(4)
    assert "patched shop/pricing.py (1 candidate(s))" in applied
    assert "shop/pricing.py:28:" not in applied
    assert "shop/pricing.py:32:" in applied
    # Step 5: the one candidate is the site upstream fixed in a second commit.
    real = section(5)
    assert "site to find: packages/compiler-sfc/src/script/definePropsDestructure.ts:106" in real
    assert "packages/compiler-sfc/src/script/definePropsDestructure.ts:106:" in real
    assert "+  if (!ctx.options.propsDestructure && !ctx.options.reactivityTransform) {" in real
    assert "1 candidate (1 pattern)" in real


@needs_shell
def test_demo_patch_applies_to_the_demo_repository(tmp_path: Path) -> None:
    repo = tmp_path / "shop"
    shutil.copytree(EXAMPLES / "shop", repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    patch = EXAMPLES / "incomplete-fix.patch"
    subprocess.run(["git", "-C", str(repo), "apply", "--check", str(patch)], check=True)


def test_demo_repository_is_importable_python() -> None:
    for path in sorted((EXAMPLES / "shop").rglob("*.py")):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


@needs_shell
def test_demo_script_says_so_when_siblint_is_not_installed(tmp_path: Path) -> None:
    """Without ``siblint`` on the PATH the script stops at once and says why."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("bash", "git", "python3", "mktemp", "dirname", "rm", "cp", "cat", "sed", "env"):
        found = shutil.which(name)
        if found is not None:
            (tools / name).symlink_to(found)
    done = subprocess.run(
        ["bash", str(EXAMPLES / "demo.sh")],
        capture_output=True,
        text=True,
        env={"PATH": str(tools), "HOME": str(tmp_path)},
        timeout=60,
        check=False,
    )
    assert done.returncode == 2
    assert done.stdout == ""
    assert "siblint is not installed" in done.stderr
    assert "pip install" in done.stderr
    assert "Traceback" not in done.stderr
