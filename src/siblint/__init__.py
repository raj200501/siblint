"""siblint: find the sibling sites a patch missed.

Public API::

    import siblint
    candidates = siblint.check("path/to/repo", diff_text)

``check`` returns a list of :class:`Candidate` objects ordered by decreasing
confidence.  See ``docs/SCHEMA.md`` for the JSON form of the same data.
"""

from __future__ import annotations

__version__ = "0.1.0"

from siblint.api import Config, analyze, check, run
from siblint.diffio import GitError, PatchError
from siblint.model import Binding, Candidate, Location, Report, Seed, Skipped

__all__ = [
    "Binding",
    "Candidate",
    "Config",
    "GitError",
    "Location",
    "PatchError",
    "Report",
    "Seed",
    "Skipped",
    "__version__",
    "analyze",
    "check",
    "run",
]
