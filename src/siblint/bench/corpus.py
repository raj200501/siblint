"""Frozen benchmark cases: loading, materializing and scoring.

A *case* is what ``bench/mine.py freeze`` wrote: a snapshot of a few files of
an upstream project at one commit, plus the sites a human changed there.  A
*task* is one experiment on a case: a seed diff handed to a system and the
*gold* sites that system should point at.

Benchmark A turns every site of a multi-site fix into the seed once, with the
remaining sites as gold.  Benchmark B has one task per case: the seed is the
first commit, the gold site is the one a later commit had to fix.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KS = (1, 5, 10)


class FixtureError(RuntimeError):
    """The fixture tree is missing or does not match its own digests."""


@dataclass(frozen=True)
class Gold:
    """Lines of the snapshot that a human changed: ``first..last``, 1-based."""

    path: str
    first: int
    last: int

    def hit_by(self, path: str, first: int, last: int) -> bool:
        return path == self.path and first <= self.last and last >= self.first


@dataclass(frozen=True)
class Prediction:
    """One ranked answer of a system: a line range it points at."""

    path: str
    first: int
    last: int
    score: float
    kind: str = ""  # siblint: the analysis that produced it
    features: tuple[tuple[str, float], ...] = ()  # siblint: ranking features


@dataclass(frozen=True)
class Task:
    case_id: str
    seed_index: int
    patch: str
    golds: tuple[Gold, ...]


@dataclass(frozen=True)
class Case:
    id: str
    bench: str  # "A" or "B"
    project: str
    language: str
    category: str
    files: tuple[tuple[str, str], ...]  # (path, sha256), sorted by path
    tasks: tuple[Task, ...]


def gold_of(site: dict[str, Any]) -> Gold:
    """Gold range of a mined site, in snapshot coordinates.

    A site that only inserts lines has no old lines of its own; the two lines
    around the insertion point stand in for it.
    """
    start, count = int(site["old_start"]), int(site["old_count"])
    if count == 0:
        return Gold(site["path"], max(1, start - 1), start)
    return Gold(site["path"], start, start + count - 1)


def _case(raw: dict[str, Any]) -> Case:
    files = tuple(sorted(raw["files"].items()))
    tasks: list[Task] = []
    if raw["benchmark"] == "A":
        sites = raw["sites"]
        for i, seed in enumerate(sites):
            golds = tuple(gold_of(s) for j, s in enumerate(sites) if j != i)
            tasks.append(Task(raw["id"], i, seed["patch"], golds))
    else:
        tasks.append(Task(raw["id"], 0, raw["seed_patch"], (gold_of(raw["target"]),)))
    return Case(
        id=raw["id"],
        bench=raw["benchmark"],
        project=raw["project"],
        language=raw["language"],
        category=raw["category"],
        files=files,
        tasks=tuple(tasks),
    )


def load_cases(fixtures: str | os.PathLike[str], bench: str) -> list[Case]:
    """All cases of one benchmark, sorted by id."""
    directory = Path(fixtures) / "cases" / bench
    if not directory.is_dir():
        raise FixtureError(f"no benchmark {bench} cases under {os.fspath(fixtures)}")
    cases = [
        _case(json.loads(path.read_text(encoding="utf-8"))) for path in directory.glob("*.json")
    ]
    cases.sort(key=lambda c: c.id)
    return cases


def blob_path(fixtures: str | os.PathLike[str], digest: str) -> Path:
    return Path(fixtures) / "blobs" / digest[:2] / digest


def materialize(case: Case, fixtures: str | os.PathLike[str], dest: str | os.PathLike[str]) -> None:
    """Write the snapshot of ``case`` below ``dest``, verifying every digest."""
    for path, digest in case.files:
        try:
            data = blob_path(fixtures, digest).read_bytes()
        except OSError as exc:
            raise FixtureError(f"{case.id}: missing blob for {path}") from exc
        if hashlib.sha256(data).hexdigest() != digest:
            raise FixtureError(f"{case.id}: blob {digest} does not match its name")
        target = Path(dest, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


# -- scoring ------------------------------------------------------------------


@dataclass(frozen=True)
class Score:
    """How one ranked list did against the gold sites of one task.

    ``new_golds[i]`` is the number of gold sites that the i-th distinct
    prediction was the first to hit; 0 means it pointed at none.  Predictions
    that only re-hit a gold site an earlier one already found are duplicates
    and are left out of the list altogether.
    """

    golds: int
    new_golds: tuple[int, ...]

    def recall_at(self, k: int) -> float:
        return sum(self.new_golds[:k]) / self.golds if self.golds else 0.0

    def hits_at(self, k: int) -> int:
        return sum(1 for n in self.new_golds[:k] if n)

    def shown_at(self, k: int) -> int:
        return min(k, len(self.new_golds))

    @property
    def reciprocal_rank(self) -> float:
        for rank, n in enumerate(self.new_golds, 1):
            if n:
                return 1.0 / rank
        return 0.0


def score(predictions: Sequence[Prediction], golds: Sequence[Gold]) -> Score:
    """Score predictions, given best first."""
    found: set[int] = set()
    new_golds: list[int] = []
    for pred in predictions:
        hit = [i for i, g in enumerate(golds) if g.hit_by(pred.path, pred.first, pred.last)]
        fresh = [i for i in hit if i not in found]
        if hit and not fresh:
            continue
        found.update(fresh)
        new_golds.append(len(fresh))
    return Score(len(golds), tuple(new_golds))


def label(predictions: Sequence[Prediction], golds: Sequence[Gold]) -> Iterator[bool]:
    """Whether each prediction points at a gold site (duplicates included)."""
    for pred in predictions:
        yield any(g.hit_by(pred.path, pred.first, pred.last) for g in golds)
