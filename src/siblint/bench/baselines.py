"""The two baselines of the benchmarks.

Both receive exactly what siblint receives, a directory and a diff, and return
ranked line ranges.  Neither parses code; they see lines and tokens.

``grep``
    What a reviewer does by hand: search for the identifiers on the lines the
    diff changed.  A line scores the summed inverse document frequency of the
    seed identifiers it contains, so a rare name counts for more than ``self``.

``clone``
    Token-clone search without anti-unification: abstract every identifier and
    literal of the changed lines to a placeholder, keep keywords and operators,
    and rank equally tall windows of the repository by the Dice similarity of
    their token bigrams.  It finds code that *looks like* the lines the diff
    touched, but does not know which part of those lines was the defect and
    which was incidental.
"""

from __future__ import annotations

import itertools
import math
import os
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from siblint import diffio
from siblint.bench.corpus import Prediction
from siblint.langs import spec_for_path
from siblint.walk import iter_source_files

LIMIT = 50
MAX_WINDOW = 8  # lines; taller seed regions are cut to their first lines
MAX_REGIONS = 20  # seed regions considered per diff by the clone baseline

_TOKEN_RE = re.compile(
    r"""(?P<id>[A-Za-z_$][A-Za-z0-9_$]*)"""
    r"""|(?P<num>\d[\w.]*)"""
    r"""|(?P<str>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
    r"""|(?P<op>[^\sA-Za-z0-9_$])"""
)

_KEYWORDS = {
    "python": (
        "False None True and as assert async await break class continue def del elif else "
        "except finally for from global if import in is lambda nonlocal not or pass raise "
        "return try while with yield self"
    ),
    "javascript": (
        "async await break case catch class const continue default delete do else export "
        "extends false finally for function if import in instanceof let new null of return "
        "static super switch this throw true try typeof undefined var void while yield "
        "interface type enum implements private protected public readonly as"
    ),
    "go": (
        "break case chan const continue default defer else fallthrough for func go goto if "
        "import interface map package range return select struct switch type var nil true "
        "false"
    ),
    "rust": (
        "as async await break const continue crate dyn else enum extern false fn for if impl "
        "in let loop match mod move mut pub ref return self Self static struct super trait "
        "true type unsafe use where while"
    ),
}
_KEYWORD_SETS = {name: frozenset(words.split()) for name, words in _KEYWORDS.items()}
_KEYWORD_SETS["typescript"] = _KEYWORD_SETS["tsx"] = _KEYWORD_SETS["javascript"]


@dataclass(frozen=True)
class _Region:
    """Lines of the before side that the diff changed (or surrounds, for an insertion)."""

    path: str
    first: int  # 1-based
    last: int
    lines: tuple[str, ...]


@dataclass(frozen=True)
class _Corpus:
    files: dict[str, list[str]]  # path -> lines
    regions: list[_Region]
    seed_lines: dict[str, set[int]]  # lines no prediction may overlap


def _family(path: str) -> str:
    spec = spec_for_path(path)
    return spec.name if spec is not None else ""


def _load(repo: str | os.PathLike[str], patch: str | bytes) -> _Corpus:
    changes, _ = diffio.changes_from_patch(repo, patch)
    files: dict[str, list[str]] = {}
    for src in iter_source_files(repo)[0]:
        with open(src.abspath, "rb") as handle:
            files[src.path] = handle.read().decode("utf-8", "replace").split("\n")
    regions: list[_Region] = []
    seed_lines: dict[str, set[int]] = {}
    for change in changes:
        side = change.before if change.disk_side == "before" else change.after
        ranges = change.before_ranges if change.disk_side == "before" else change.after_ranges
        lines = side.decode("utf-8", "replace").split("\n")
        files.setdefault(change.path, lines)
        taken = seed_lines.setdefault(change.path, set())
        for lo, hi in ranges:
            if hi < lo:  # insertion point between lines hi and lo
                first, last = max(1, hi), min(len(lines), lo)
            else:
                first, last = lo, hi
                taken.update(range(lo, hi + 1))
            if first <= last:
                regions.append(_Region(change.path, first, last, tuple(lines[first - 1 : last])))
    return _Corpus(files, regions, seed_lines)


def _identifiers(line: str) -> list[str]:
    return [m.group() for m in _TOKEN_RE.finditer(line) if m.lastgroup == "id"]


def grep(
    repo: str | os.PathLike[str], patch: str | bytes, *, limit: int = LIMIT
) -> list[Prediction]:
    """Identifier grep, ranked by the rarity of the matched seed identifiers."""
    corpus = _load(repo, patch)
    query = {
        name for region in corpus.regions for line in region.lines for name in _identifiers(line)
    }
    if not query:
        return []
    seed_paths = {region.path for region in corpus.regions}
    frequency: Counter[str] = Counter()
    matched: list[tuple[str, int, frozenset[str]]] = []
    total_lines = 0
    for path, lines in corpus.files.items():
        total_lines += len(lines)
        for number, line in enumerate(lines, 1):
            names = query.intersection(_identifiers(line))
            if names:
                frequency.update(names)
                matched.append((path, number, frozenset(names)))
    weight = {name: math.log(1.0 + total_lines / count) for name, count in frequency.items()}
    norm = math.fsum(weight.values()) or 1.0  # fsum: independent of set and dict order
    ranked: list[tuple[float, bool, str, int]] = []
    for path, number, found in matched:
        if number in corpus.seed_lines.get(path, ()):
            continue
        value = math.fsum(weight[name] for name in found) / norm
        ranked.append((-value, path not in seed_paths, path, number))
    ranked.sort()
    return [Prediction(path, number, number, -value) for value, _, path, number in ranked[:limit]]


def _normalize(line: str, keywords: frozenset[str], comment: str) -> list[str]:
    """Tokens of one line with names and literals abstracted; a comment ends the line."""
    out: list[str] = []
    for m in _TOKEN_RE.finditer(line):
        group = m.lastgroup
        if group == "id":
            text = m.group()
            out.append(text if text in keywords else "ID")
        elif group == "num":
            out.append("NUM")
        elif group == "str":
            out.append("STR")
        elif line.startswith(comment, m.start()):
            break
        else:
            out.append(m.group())
    return out


def _bigrams(tokens: Sequence[str]) -> Counter[tuple[str, str]]:
    return Counter(itertools.pairwise(tokens))


def clone(
    repo: str | os.PathLike[str], patch: str | bytes, *, limit: int = LIMIT
) -> list[Prediction]:
    """Token-clone search: windows whose abstracted tokens resemble the changed lines."""
    corpus = _load(repo, patch)
    best: dict[tuple[str, int, int], float] = {}
    normalized: dict[str, list[list[str]]] = {}
    for region in corpus.regions[:MAX_REGIONS]:
        family = _family(region.path)
        keywords = _KEYWORD_SETS.get(family, frozenset())
        comment = "#" if family == "python" else "//"
        height = min(MAX_WINDOW, len(region.lines))
        seed_tokens = [
            t for line in region.lines[:height] for t in _normalize(line, keywords, comment)
        ]
        seed = _bigrams(seed_tokens)
        seed_size = sum(seed.values())
        if seed_size == 0:
            continue
        for path, lines in corpus.files.items():
            if _family(path) != family:
                continue
            if path not in normalized:
                normalized[path] = [_normalize(line, keywords, comment) for line in lines]
            rows = normalized[path]
            taken = corpus.seed_lines.get(path, ())
            for start in range(len(rows) - height + 1):
                tokens = [t for row in rows[start : start + height] for t in row]
                if len(tokens) < 2:
                    continue
                if any(n in taken for n in range(start + 1, start + height + 1)):
                    continue
                grams = _bigrams(tokens)
                shared = sum(
                    min(count, grams[gram]) for gram, count in seed.items() if gram in grams
                )
                if not shared:
                    continue
                value = 2.0 * shared / (seed_size + sum(grams.values()))
                key = (path, start + 1, start + height)
                if value > best.get(key, 0.0):
                    best[key] = value
    seed_paths = {region.path for region in corpus.regions}
    ranked = sorted(
        (
            (-value, path not in seed_paths, path, first, last)
            for (path, first, last), value in best.items()
        )
    )
    out: list[Prediction] = []
    used: dict[str, list[tuple[int, int]]] = {}
    for value, _, path, first, last in ranked:
        if any(first <= b and last >= a for a, b in used.get(path, ())):
            continue  # overlaps a better window of the same file
        used.setdefault(path, []).append((first, last))
        out.append(Prediction(path, first, last, -value))
        if len(out) >= limit:
            break
    return out
