"""Public data model: what ``siblint.check`` returns and what the reporters print.

These dataclasses are the single source of truth for the JSON schema described
in ``docs/SCHEMA.md``; ``to_json`` on each of them produces exactly the
documented shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Version of the JSON document produced by ``siblint check --format json``.
SCHEMA_VERSION = "1.0"

ANALYSIS_PATTERN = "pattern"
ANALYSIS_PARITY = "parity"


@dataclass(frozen=True)
class Location:
    """A span in a file of the checked repository."""

    path: str  # repository-relative, POSIX separators
    start_line: int  # 1-based, inclusive
    end_line: int  # 1-based, inclusive
    start_col: int  # 0-based byte column of the first byte
    end_col: int  # 0-based byte column one past the last byte
    start_byte: int
    end_byte: int

    def to_json(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "start_col": self.start_col,
            "end_col": self.end_col,
            "start_byte": self.start_byte,
            "end_byte": self.end_byte,
        }


@dataclass(frozen=True)
class Binding:
    """What one hole of the pattern bound to at the seed and at the candidate."""

    hole: str  # "$1", "$2", ...
    kind: str  # node kind the hole was generalized from, e.g. "identifier"
    seed: str  # text at the seed site
    site: str  # text at the candidate site
    widened: bool = False  # the hole bound a whole subtree instead of a leaf

    def to_json(self) -> dict[str, Any]:
        return {
            "hole": self.hole,
            "kind": self.kind,
            "seed": self.seed,
            "site": self.site,
            "widened": self.widened,
        }


@dataclass(frozen=True)
class Seed:
    """The edit in the diff that a candidate was derived from."""

    path: str
    start_line: int  # span of the edited code on the *before* side
    end_line: int
    before: str  # edited code before the change
    after: str  # edited code after the change
    pattern: str  # rendered generalized pattern (before side)
    replacement: str  # rendered generalized replacement (after side)
    pattern_id: str  # stable fingerprint of the generalized edit

    def to_json(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "before": self.before,
            "after": self.after,
            "pattern": self.pattern,
            "replacement": self.replacement,
            "pattern_id": self.pattern_id,
        }


@dataclass(frozen=True)
class Candidate:
    """One sibling site the diff did not touch."""

    id: str  # stable id, "SIB-" + 12 hex digits
    analysis: str  # ANALYSIS_PATTERN or ANALYSIS_PARITY
    location: Location
    snippet: str  # source text at the candidate site
    confidence: float  # calibrated probability in [0, 1]
    message: str  # one-line summary
    seed: Seed
    bindings: tuple[Binding, ...] = ()
    evidence: tuple[str, ...] = ()  # human-readable reasons, most important first
    features: dict[str, float] = field(default_factory=dict)  # ranking features
    patch: str | None = None  # unified diff of the transplanted edit, if any

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "analysis": self.analysis,
            "location": self.location.to_json(),
            "snippet": self.snippet,
            "confidence": round(self.confidence, 4),
            "message": self.message,
            "seed": self.seed.to_json(),
            "bindings": [b.to_json() for b in self.bindings],
            "evidence": list(self.evidence),
            "features": {k: round(v, 4) for k, v in sorted(self.features.items())},
            "patch": self.patch,
        }


@dataclass(frozen=True)
class Skipped:
    """An edit or file that the analysis could not use, and why."""

    path: str
    reason: str
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"path": self.path, "reason": self.reason, "detail": self.detail}


@dataclass(frozen=True)
class Report:
    """Everything one ``check`` run produced."""

    candidates: tuple[Candidate, ...]
    skipped: tuple[Skipped, ...] = ()
    stats: dict[str, float] = field(default_factory=dict)
    tool_version: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "tool": {"name": "siblint", "version": self.tool_version},
            "candidates": [c.to_json() for c in self.candidates],
            "skipped": [s.to_json() for s in self.skipped],
            "stats": {k: round(v, 4) for k, v in sorted(self.stats.items())},
        }
