"""The check pipeline: diff -> patterns -> matches -> ranked candidates."""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from siblint import __version__
from siblint.langs import Lang, get_lang, spec_for_path
from siblint.match import Match, MatchOptions, find_matches, match_features
from siblint.model import (
    ANALYSIS_PATTERN,
    Binding,
    Candidate,
    Location,
    Report,
    Seed,
    Skipped,
)
from siblint.pattern import MODE_INSERT, GeneralizeOptions, Pattern, generalize
from siblint.transplant import transplant
from siblint.tree import FlatTree, parse
from siblint.treediff import Edit, EditGroup, coalesce, extract_edits, is_noop, match_trees

if TYPE_CHECKING:
    from siblint.search import Corpus

__all__ = ["Config", "analyze", "check", "run"]

BASELINE_FILE = ".siblint-baseline.json"
_SUPPRESS_RE = re.compile(rb"siblint:\s*ignore(?!-file)(?:\[([A-Za-z0-9_,\- ]+)\])?")
_SUPPRESS_FILE_RE = re.compile(rb"siblint:\s*ignore-file")


#: What ``siblint check`` reports by default.  Confidence is a fitted
#: probability; the threshold was chosen from the sweep in bench/CALIBRATION.md
#: (see docs/DESIGN.md, "Ranking and confidence").
DEFAULT_MIN_CONFIDENCE = 0.2
#: The most candidates ``siblint check`` reports by default.
DEFAULT_MAX_CANDIDATES = 50


@dataclass(frozen=True)
class Config:
    """Knobs of one check run.  The defaults are what the CLI uses."""

    ring: int = 3  # enclosing ancestors kept as context (0 disables the ring)
    widen: bool = True  # let holes bind subtrees / kept nodes align partially
    consistent: bool = True  # non-linear patterns: same name binds consistently
    transplant_filter: bool = True  # drop candidates whose transplant fails
    coalesce: bool = True  # treat the parts of one change to one expression as one edit
    parity: bool = True  # run the enumeration-parity analysis
    use_index: bool = True  # prune files with the on-disk index
    min_confidence: float = 0.0  # drop candidates below this confidence
    max_candidates: int = 0  # keep only the top N (0 = all)
    max_file_size: int = 1_000_000  # bytes; larger files are not analysed
    max_matches_per_pattern: int = 5000
    baseline: str | None = None  # path of a baseline file (default: repo root)
    only: tuple[str, ...] = ()  # report only candidates whose id starts with one of these
    hand_set_weights: bool = False  # score as before the fit (a benchmark ablation)
    cutoff: bool = True  # stop matching a pattern with too many matches to be reported
    index_dir: str | None = None  # where the index lives (default: <repo>/.siblint)


class ChangeLike(Protocol):
    """What the pipeline needs to know about one changed file."""

    @property
    def path(self) -> str: ...
    @property
    def old_path(self) -> str: ...
    @property
    def before(self) -> bytes: ...
    @property
    def after(self) -> bytes: ...
    @property
    def before_ranges(self) -> tuple[tuple[int, int], ...]: ...
    @property
    def after_ranges(self) -> tuple[tuple[int, int], ...]: ...
    @property
    def disk_side(self) -> str: ...


@dataclass
class _Seeded:
    pattern: Pattern
    change: ChangeLike
    seed: Seed
    #: For the pattern of one part of a coalesced edit: the pattern of the whole.
    whole: _Seeded | None = None


def check(
    repo: str | os.PathLike[str],
    diff: str | bytes | os.PathLike[str] | None = None,
    *,
    base: str = "HEAD",
    config: Config | None = None,
) -> list[Candidate]:
    """Find sibling sites that ``diff`` did not touch.

    ``diff`` is unified-diff text, or a path to a patch file.  When it is
    ``None`` the working tree of ``repo`` is compared with the git ref
    ``base``.  Returns candidates ordered by decreasing confidence.

    Raises :class:`siblint.PatchError` when ``diff`` is malformed or has text
    but no diff in it (one line of text that is not the path of a file is
    taken for a mistyped path; an empty string is a diff without changes),
    and :class:`siblint.GitError` when git fails.
    """
    return list(run(repo, diff, base=base, config=config).candidates)


def run(
    repo: str | os.PathLike[str],
    diff: str | bytes | os.PathLike[str] | None = None,
    *,
    base: str = "HEAD",
    config: Config | None = None,
) -> Report:
    """Like :func:`check` but returns the full :class:`~siblint.model.Report`."""
    from siblint import diffio

    changes: Sequence[ChangeLike]
    if diff is None:
        changes, skipped = diffio.changes_from_git(repo, base)
    else:
        if isinstance(diff, os.PathLike) or (
            isinstance(diff, str) and "\n" not in diff and os.path.isfile(diff)
        ):
            data: str | bytes = Path(os.fspath(diff)).read_bytes()
        else:
            data = diff
            if isinstance(diff, str) and diff.strip() and "\n" not in diff.strip():
                # One line cannot be a diff: it was meant as a path.
                raise diffio.PatchError(
                    f"{diff.strip()!r} is neither a unified diff nor the path of a file"
                )
        changes, skipped = diffio.changes_from_patch(repo, data)
    return analyze(repo, changes, config=config, skipped=skipped)


def analyze(
    repo: str | os.PathLike[str],
    changes: Iterable[ChangeLike],
    *,
    config: Config | None = None,
    skipped: Iterable[Skipped] = (),
) -> Report:
    """Run the analysis for already-loaded file changes."""
    cfg = config or Config()
    root = os.fspath(repo)
    t_start = time.perf_counter()
    skips = list(skipped)
    changes = list(changes)

    seeded = _patterns(changes, cfg, skips)
    t_patterns = time.perf_counter()

    covered: dict[str, tuple[tuple[int, int], ...]] = {}
    disk_bytes: dict[str, bytes] = {}
    for ch in changes:
        ranges = ch.before_ranges if ch.disk_side == "before" else ch.after_ranges
        covered[ch.path] = ranges
        disk_bytes[ch.path] = ch.before if ch.disk_side == "before" else ch.after

    stats: dict[str, float] = {"edits": float(len(seeded))}
    candidates: list[Candidate] = []
    hidden = _Suppressor(root, cfg, disk_bytes)
    if seeded or (cfg.parity and changes):
        from siblint.search import Corpus

        corpus = Corpus(root, cfg)
        # Parity first: an enumeration it reports as lacking a key is not also
        # reported as a place to insert the seed's element.
        claimed: dict[str, list[tuple[int, int]]] = {}
        if cfg.parity:
            from siblint.parity import parity_candidates

            for c in _dedupe(parity_candidates(corpus, changes, covered, cfg)):
                if not hidden(c):
                    candidates.append(c)
                    span = (c.location.start_byte, c.location.end_byte)
                    claimed.setdefault(c.location.path, []).append(span)
        candidates.extend(_pattern_candidates(corpus, seeded, covered, cfg, stats, hidden, claimed))
        stats.update(corpus.stats())
    if cfg.only:
        candidates = [c for c in candidates if c.id.startswith(cfg.only)]
    candidates.sort(key=lambda c: (-c.confidence, c.location.path, c.location.start_byte, c.id))
    if cfg.min_confidence > 0:
        candidates = [c for c in candidates if c.confidence >= cfg.min_confidence]
    if cfg.max_candidates > 0:
        candidates = candidates[: cfg.max_candidates]
    t_end = time.perf_counter()
    stats["seconds_patterns"] = t_patterns - t_start
    stats["seconds_total"] = t_end - t_start
    return Report(tuple(candidates), tuple(skips), stats, __version__)


# -- diff -> patterns -------------------------------------------------------


def _patterns(changes: Sequence[ChangeLike], cfg: Config, skips: list[Skipped]) -> list[_Seeded]:
    out: list[_Seeded] = []
    seen: set[str] = set()
    opts = GeneralizeOptions(ring=cfg.ring, sibling_window=2 if cfg.ring else 0)
    for ch in changes:
        spec = spec_for_path(ch.path)
        if spec is None:
            continue
        if max(len(ch.before), len(ch.after)) > cfg.max_file_size:
            skips.append(Skipped(ch.path, "too_large", "changed file exceeds max_file_size"))
            continue
        if b"\0" in ch.before[:8192] or b"\0" in ch.after[:8192]:
            skips.append(Skipped(ch.path, "binary"))
            continue
        lang = get_lang(spec.name)
        t1 = parse(lang, ch.before)
        t2 = parse(lang, ch.after)
        mapping = match_trees(t1, t2)
        edits = [e for e in extract_edits(t1, t2, mapping) if not is_noop(t1, t2, e)]
        groups = coalesce(t1, t2, edits) if cfg.coalesce else [EditGroup(e) for e in edits]
        for group in groups:
            pat = _generalized(lang, ch, t1, t2, group.edit, opts, seen, skips)
            whole = None
            if pat is not None:
                whole = _seeded(pat, ch, None)
                out.append(whole)
            for part in group.parts:
                # The parts stay in the search: a site can need half of a
                # change.  They rank below the whole and never repeat it.
                pat = _generalized(
                    lang, ch, t1, t2, part, opts, seen, skips if whole is None else None
                )
                if pat is not None:
                    out.append(_seeded(pat, ch, whole))
    return out


def _generalized(
    lang: Lang,
    ch: ChangeLike,
    t1: FlatTree,
    t2: FlatTree,
    edit: Edit,
    opts: GeneralizeOptions,
    seen: set[str],
    skips: list[Skipped] | None,
) -> Pattern | None:
    """The pattern of ``edit`` unless it cannot be generalized or is a repeat."""
    pat = generalize(lang, ch.path, t1, t2, edit, opts)
    if isinstance(pat, str):
        if skips is not None:
            line = t1.line_of_byte(t1.start[edit.b_nodes[0]]) if edit.b_nodes else 0
            skips.append(Skipped(ch.path, f"edit_{pat}", f"line {line}" if line else ""))
        return None
    if pat.fingerprint in seen:
        return None
    seen.add(pat.fingerprint)
    return pat


def _seeded(pat: Pattern, ch: ChangeLike, whole: _Seeded | None) -> _Seeded:
    seed = Seed(
        path=ch.old_path,
        start_line=pat.seed_lines[0],
        end_line=pat.seed_lines[1],
        before=pat.before_text,
        after=pat.after_text,
        pattern=pat.rendered,
        replacement=pat.rendered_replacement,
        pattern_id=pat.fingerprint,
    )
    return _Seeded(pat, ch, seed, whole)


# -- patterns -> candidates -------------------------------------------------


def _overlaps(ranges: tuple[tuple[int, int], ...], first: int, last: int) -> bool:
    for lo, hi in ranges:
        if hi < lo:  # empty range: an insertion point between lines hi and lo
            if first <= lo and last >= hi:
                return True
        elif first <= hi and last >= lo:
            return True
    return False


def _proximity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    pa, pb = a.split("/")[:-1], b.split("/")[:-1]
    if pa == pb:
        return 0.7
    common = 0
    for x, y in zip(pa, pb, strict=False):
        if x != y:
            break
        common += 1
    depth = max(len(pa), len(pb), 1)
    return 0.5 * common / depth


def _site_span(pat: Pattern, tree: FlatTree, m: Match) -> tuple[int, int]:
    kids = m.kids
    if pat.mode == MODE_INSERT:
        if not kids:  # an empty container, e.g. the argument list of ``f()``
            return tree.start[m.parent], tree.end[m.parent]
        anchor = kids[m.lo - 1] if m.lo > 0 else kids[m.lo]
        return tree.start[anchor], tree.end[anchor]
    return tree.start[kids[m.lo]], tree.end[kids[m.lo + len(pat.focus) - 1]]


#: The coefficients siblint had before any fit.  Kept as the point of
#: comparison for the calibration report and as a benchmark ablation.
HAND_SET_WEIGHTS: dict[str, float] = {
    "bias": -3.0,
    "focus_sim": 1.0,
    "ring_sim": 2.2,
    "bind_same": 2.0,
    "proximity": 1.2,
    "exact_shape": 0.6,
    "sig": 0.5,
    "log_matches": -0.9,
    "partial": -1.5,
}


def score(features: dict[str, float], weights: dict[str, float] | None = None) -> float:
    """Confidence in [0, 1] from the ranking features.

    A logistic model; the coefficients live in ``siblint/calibration.json`` and
    are fitted by ``siblint bench calibrate`` (see docs/DESIGN.md).
    """
    if weights is None:
        weights = _weights()
    z = weights.get("bias", 0.0)
    for name, w in weights.items():
        if name != "bias":
            z += w * features.get(name, 0.0)
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


#: Added to the logit a candidate needs, so that rounding in :func:`score`
#: can never put a candidate above a threshold that :func:`match_limit` ruled out.
_LIMIT_SLACK = 1e-6


def match_limit(
    weights: dict[str, float], sig: float, partial: float, min_confidence: float
) -> float:
    """How many matches a pattern can have before none of them can be reported.

    Confidence falls with the number of sites a pattern matches, and every
    other feature is bounded: the features of one match lie in [0, 1], and no
    more holes are bound to the seed's text (``bind_same``) than are bound at
    all (``bind_cover``).  So there is a count beyond which even a perfect
    match stays below ``min_confidence``, and a pattern that has passed it
    need not be matched any further.  ``sig`` and ``partial`` are the two
    features that are known for the pattern as a whole.  Returns ``inf`` when
    there is no such count.
    """
    slope = weights.get("log_matches", 0.0)
    if slope >= 0.0 or not 0.0 < min_confidence < 1.0:
        return math.inf
    best = 0.0
    for name, w in weights.items():
        if name == "bias":
            best += w
        elif name == "sig":
            best += w * sig
        elif name == "partial":
            best += w * partial
        elif name not in ("log_matches", "bind_same", "bind_cover"):
            best += max(0.0, w)
    same, cover = weights.get("bind_same", 0.0), weights.get("bind_cover", 0.0)
    best += max(0.0, cover, same + cover)
    need = math.log(min_confidence / (1.0 - min_confidence))
    return float(10.0 ** min(300.0, (best - need + _LIMIT_SLACK) / -slope))


_MODEL: tuple[dict[str, float], float] | None = None


def _model() -> tuple[dict[str, float], float]:
    """The coefficients for pattern candidates and the factor for parity scores."""
    global _MODEL
    if _MODEL is None:
        data = json.loads(Path(__file__).with_name("calibration.json").read_text())
        weights = {k: float(v) for k, v in data["weights"].items()}
        _MODEL = (weights, float(data.get("parity_scale", 1.0)))
    return _MODEL


def _weights() -> dict[str, float]:
    return _model()[0]


def parity_scale() -> float:
    """Factor from a hand-set parity score to a confidence."""
    return _model()[1]


@dataclass
class _Pending:
    """A match that passed the cheap filters and awaits its transplant."""

    confidence: float
    seeded: _Seeded
    path: str
    tree: FlatTree
    match: Match
    start: int
    end: int
    first: int
    last: int
    features: dict[str, float]
    snippet: str
    id: str
    n_matches: int


#: Confidence factor for a candidate whose transplant failed; only seen when
#: the transplant filter is off, because the filter drops such candidates.
FAILED_TRANSPLANT_FACTOR = 0.5


def _pattern_candidates(
    corpus: Corpus,
    seeded: list[_Seeded],
    covered: dict[str, tuple[tuple[int, int], ...]],
    cfg: Config,
    stats: dict[str, float],
    hidden: Callable[[Candidate], bool],
    claimed: dict[str, list[tuple[int, int]]],
) -> list[Candidate]:
    opts = MatchOptions(
        widen=cfg.widen,
        consistent=cfg.consistent,
        use_ring=cfg.ring > 0,
        max_matches=cfg.max_matches_per_pattern,
    )
    model = HAND_SET_WEIGHTS if cfg.hand_set_weights else None
    by_lang: dict[str, list[_Seeded]] = {}
    for s in seeded:
        by_lang.setdefault(s.pattern.lang.name, []).append(s)
    # Matches at sites the diff itself changes are not matches to report, and
    # they are not counted either: a tree from before the change has them (the
    # seed's own site among them) and a tree from after it does not, and the
    # count should not depend on whether the patch has been applied yet.  (The
    # two trees can still differ next to the seed; docs/DESIGN.md, section 8,
    # says how.)  Where the whole of a
    # coalesced edit matches, its parts say nothing new, and that holds for a
    # site the diff touched as well: the parts are not reported in its place.
    raw: list[tuple[_Seeded, str, FlatTree, Match, int, int, int, int]] = []
    counts: dict[str, int] = {}
    whole_sites: dict[tuple[int, str], list[tuple[int, int]]] = {}
    wholes = {id(s.whole) for s in seeded if s.whole is not None}
    # A pattern with more matches than its limit cannot be reported at this
    # threshold whatever the rest of the repository holds (``match_limit``),
    # so it is not matched any further, and a file that only such patterns
    # could match is not read.  The whole of a coalesced edit is the one
    # exception: its sites hide its parts, so it is matched for as long as one
    # of its parts is still in the running.
    weights = model if model is not None else _weights()
    limits = {
        id(s): match_limit(
            weights, _sig(s.pattern), 0.0 if s.whole is None else 1.0, cfg.min_confidence
        )
        if cfg.cutoff
        else math.inf
        for s in seeded
    }
    parts: dict[int, list[int]] = {}
    for s in seeded:
        if s.whole is not None:
            parts.setdefault(id(s.whole), []).append(id(s))
    cut: set[int] = set()
    found = 0
    for lang_name, group in by_lang.items():
        lang = get_lang(lang_name)
        live = group
        for path in corpus.paths(lang_name):
            wanted = [s for s in live if corpus.may_match(s.pattern, path)]
            if not wanted:
                continue
            tree = corpus.tree(lang, path)
            if tree is None:
                continue
            ranges = covered.get(path)
            newly_cut = False
            for s in wanted:
                pat = s.pattern
                is_cut = id(s) in cut  # still matched, for the sake of its parts
                for m in find_matches(pat, tree, opts):
                    found += 1
                    start, end = _site_span(pat, tree, m)
                    if id(s) in wholes:
                        whole_sites.setdefault((id(s), path), []).append((start, end))
                    if is_cut:
                        continue
                    first = tree.line_of_byte(start)
                    last = tree.line_of_byte(max(start, end - 1))
                    if ranges is not None:
                        # An insertion point sits just after (or before) its anchor.
                        reach = last + 1 if pat.mode == MODE_INSERT else last
                        if _overlaps(ranges, first, reach):
                            continue
                        if (
                            path == s.change.path
                            and s.change.disk_side == "before"
                            and tree.start[m.parent] == _seed_parent_start(s)
                            and m.lo == pat.seed_lo
                        ):
                            continue
                    counts[pat.fingerprint] = counts.get(pat.fingerprint, 0) + 1
                    raw.append((s, path, tree, m, start, end, first, last))
                if not is_cut and counts.get(pat.fingerprint, 0) > limits[id(s)]:
                    cut.add(id(s))
                    newly_cut = True
            if newly_cut:
                live = [
                    s
                    for s in live
                    if id(s) not in cut or any(p not in cut for p in parts.get(id(s), ()))
                ]
    if cut:
        raw = [entry for entry in raw if id(entry[0]) not in cut]
    stats["raw_matches"] = float(found)
    stats["patterns_cut"] = float(len(cut))

    # Everything cheap first: position filters, features, confidence and the
    # id, for every match.  The id's ordinal counts matches in file order, so
    # it cannot depend on which candidates are transplanted or reported later.
    pending: list[_Pending] = []
    ordinals: dict[tuple[str, str, str], int] = {}
    for s, path, tree, m, start, end, first, last in raw:
        pat = s.pattern
        if s.whole is not None and any(
            start < hi and lo < end for lo, hi in whole_sites.get((id(s.whole), path), ())
        ):
            continue
        if pat.mode == MODE_INSERT and any(
            lo <= start and end <= hi for lo, hi in claimed.get(path, ())
        ):
            continue  # the parity analysis reports this container
        feats = match_features(pat, tree, m)
        feats["proximity"] = _proximity(path, s.change.path)
        feats["sig"] = _sig(pat)
        feats["log_matches"] = math.log10(counts[pat.fingerprint])
        feats["partial"] = 0.0 if s.whole is None else 1.0
        snippet = _lines(tree, first, last)
        norm = " ".join(snippet.split())
        key = (pat.fingerprint, path, norm)
        ordinal = ordinals.get(key, 0)
        ordinals[key] = ordinal + 1
        cid = _candidate_id(ANALYSIS_PATTERN, pat.fingerprint, path, norm, ordinal)
        pending.append(
            _Pending(
                score(feats, model),
                s,
                path,
                tree,
                m,
                start,
                end,
                first,
                last,
                feats,
                snippet,
                cid,
                counts[pat.fingerprint],
            )
        )

    # The expensive step, best first, only for as many as can be reported.
    # ``confidence`` is an upper bound on the final value (a failed transplant
    # only lowers it), so once ``max_candidates`` candidates are at least as
    # confident as the next match, nothing later can displace them.
    pending.sort(key=lambda p: (-p.confidence, p.path, p.start, p.id))
    out: list[Candidate] = []
    taken: set[tuple[str, int, int]] = set()
    appended: set[tuple[str, str, int]] = set()  # (pattern, path, container) of edge inserts
    floor: list[float] = []  # min-heap of the max_candidates best final confidences
    transplants = 0
    for item in pending:
        if item.confidence < cfg.min_confidence:
            break
        if 0 < cfg.max_candidates <= len(floor) and item.confidence <= floor[0]:
            break
        if cfg.only and not item.id.startswith(cfg.only):
            continue  # ids are known before the transplant: skip what was not asked for
        site = (item.path, item.start, item.end)
        if site in taken:
            continue  # a more confident pattern already reported this site
        pat = item.seeded.pattern
        tree, m = item.tree, item.match
        # An element the seed put at the start or end of its container is
        # missing from a similar container once, not once per element.
        container = (pat.fingerprint, item.path, tree.start[m.parent])
        if pat.edge_insert and container in appended:
            continue
        result = transplant(pat, tree, m)
        transplants += 1
        feats = item.features
        feats["transplant"] = 1.0 if result is not None else 0.0
        seed_names = result[1].seed_names if result is not None else ()
        feats["seed_names"] = float(len(seed_names))
        confidence = item.confidence
        patch = None
        if result is None:
            if cfg.transplant_filter:
                continue
            confidence *= FAILED_TRANSPLANT_FACTOR
            if confidence < cfg.min_confidence:
                continue
        else:
            from siblint.diffio import unified_diff

            patch = unified_diff(item.path, tree.src, result[0]) or None
        candidate = Candidate(
            id=item.id,
            analysis=ANALYSIS_PATTERN,
            location=Location(
                path=item.path,
                start_line=item.first,
                end_line=item.last,
                start_col=tree.column(item.start),
                end_col=tree.column(item.end),
                start_byte=item.start,
                end_byte=item.end,
            ),
            snippet=item.snippet,
            confidence=confidence,
            message=_message(pat, item.seeded.seed),
            seed=item.seeded.seed,
            bindings=_bindings(pat, tree, m),
            evidence=_evidence(pat, feats, item.n_matches, tree, m, seed_names),
            features=feats,
            patch=patch,
        )
        if hidden(candidate):
            continue
        taken.add(site)
        appended.add(container)
        out.append(candidate)
        if cfg.max_candidates > 0:
            if len(floor) < cfg.max_candidates:
                heapq.heappush(floor, confidence)
            elif confidence > floor[0]:
                heapq.heapreplace(floor, confidence)
    stats["transplants"] = float(transplants)
    return out


def _sig(pat: Pattern) -> float:
    """The size of the pattern's concrete signature, as a ranking feature."""
    return min(pat.n_sig, 6) / 6.0


def _lines(tree: FlatTree, first: int, last: int) -> str:
    """Source lines ``first..last`` with their common indentation removed."""
    import textwrap

    start = tree.line_start(first)
    end = tree.line_start(last + 1) if last < tree.line_count() else len(tree.src)
    text = tree.src[start:end].decode("utf-8", "replace").replace("\r\n", "\n")
    return textwrap.dedent(text).rstrip("\n")


def _seed_parent_start(s: _Seeded) -> int:
    return s.pattern.seed_parent_start


def _candidate_id(analysis: str, pattern_id: str, path: str, norm: str, ordinal: int) -> str:
    h = hashlib.sha256()
    for part in (analysis, pattern_id, path, norm, str(ordinal)):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\0")
    return "SIB-" + h.hexdigest()[:12]


def candidate_id(analysis: str, pattern_id: str, path: str, snippet: str, ordinal: int) -> str:
    """Stable candidate id (see docs/SCHEMA.md)."""
    return _candidate_id(analysis, pattern_id, path, " ".join(snippet.split()), ordinal)


def _message(pat: Pattern, seed: Seed) -> str:
    what = {
        "replace": "has the same shape as code this diff rewrote",
        "insert": "is a parallel site where this diff inserted code",
        "delete": "still contains code this diff removed elsewhere",
    }[pat.mode]
    return f"possible missed sibling: {what} at {seed.path}:{seed.start_line}"


def _bindings(pat: Pattern, tree: FlatTree, m: Match) -> tuple[Binding, ...]:
    out: list[Binding] = []
    names = pat.lang.kind_names
    for v in pat.vars:
        node = m.bind.get(v.index)
        if node is None:
            continue
        out.append(
            Binding(
                hole=v.name,
                kind=names[v.kind],
                seed=v.text,
                site=_clip(tree.text(node), 120),
                widened=v.index in m.widened,
            )
        )
    return tuple(out)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _evidence(
    pat: Pattern,
    feats: dict[str, float],
    n_matches: int,
    tree: FlatTree,
    m: Match,
    seed_names: Sequence[int] = (),
) -> tuple[str, ...]:
    out: list[str] = []
    if pat.n_sig:
        tokens = ", ".join(f"`{t}`" for t in pat.sig_token_texts[:4])
        detail = f" including {tokens}" if tokens else ""
        out.append(f"contains the {pat.n_sig} syntax node(s) the edit rewrote or deleted{detail}")
    else:
        out.append("has the code shape the edit was applied to and lacks the edit's result")
    n_vars = len(pat.vars)
    if n_vars:
        same = round(feats["bind_same"] * n_vars)
        out.append(f"{len(m.bind)} of {n_vars} holes bound, {same} to the same text as the seed")
    if pat.ring:
        chain = " > ".join(pat.lang.kind_names[level.kind] for level in pat.ring)
        out.append(f"context ring similarity {feats['ring_sim']:.2f} (seed ring: {chain})")
    if m.widened or not m.exact_shape:
        out.append("matched loosely: a hole bound a larger expression or the shapes differ")
    out.append(
        f"the pattern matches {n_matches} site(s) in the searched files"
        + ("; transplanted edit parses" if feats.get("transplant") else "; no transplant")
    )
    if seed_names:
        names = ", ".join(f"`{pat.vars[v].text}`" for v in seed_names[:4])
        out.append(f"the patch takes {names} from the seed: this site has no counterpart for it")
    return tuple(out)


def _dedupe(cands: list[Candidate]) -> list[Candidate]:
    """Keep the most confident candidate per site."""
    best: dict[tuple[str, int, int, str], Candidate] = {}
    for c in cands:
        key = (c.location.path, c.location.start_byte, c.location.end_byte, c.analysis)
        cur = best.get(key)
        if cur is None or c.confidence > cur.confidence:
            best[key] = c
    return list(best.values())


# -- suppression ------------------------------------------------------------


class BaselineError(ValueError):
    """The baseline file cannot be used."""


def load_baseline(root: str, cfg: Config) -> set[str]:
    """Ids hidden by the baseline file.

    The default file may be absent.  A file that was asked for by name, or
    that exists but does not hold a baseline, raises :class:`BaselineError`:
    a baseline hides findings, so one that is not read must not go unnoticed.
    """
    path = Path(cfg.baseline) if cfg.baseline else Path(root) / BASELINE_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if cfg.baseline:
            raise BaselineError(f"cannot read the baseline {path}: no such file") from None
        return set()
    except (OSError, UnicodeDecodeError) as err:
        raise BaselineError(f"cannot read the baseline {path}: {err}") from None
    try:
        data = json.loads(text)
    except ValueError as err:
        raise BaselineError(f"the baseline {path} is not JSON: {err}") from None
    ids = data.get("ignored") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise BaselineError(
            f'the baseline {path} must be an object with a list of ids under "ignored"'
        )
    return set(ids)


def write_baseline(path: str | os.PathLike[str], candidates: Iterable[Candidate]) -> None:
    ids = sorted({c.id for c in candidates})
    Path(path).write_text(json.dumps({"version": 1, "ignored": ids}, indent=2) + "\n")


class _Suppressor:
    """Decides whether a candidate is hidden by the baseline or a comment."""

    def __init__(self, root: str, cfg: Config, disk: dict[str, bytes]) -> None:
        self._root = root
        self._disk = disk
        self._baseline = load_baseline(root, cfg)
        self._lines: dict[str, list[bytes] | None] = {}

    def __call__(self, c: Candidate) -> bool:
        if c.id in self._baseline:
            return True
        path = c.location.path
        if path not in self._lines:
            data: bytes | None
            try:
                data = Path(self._root, path).read_bytes()
            except OSError:
                data = self._disk.get(path)
            if data is None:
                self._lines[path] = []
            elif _SUPPRESS_FILE_RE.search(data[:2048]):
                self._lines[path] = None  # the whole file is suppressed
            else:
                self._lines[path] = data.split(b"\n")
        lines = self._lines[path]
        return lines is None or _suppressed(lines, c)


def _suppressed(lines: list[bytes], c: Candidate) -> bool:
    for ln in (c.location.start_line, c.location.start_line - 1):
        if 1 <= ln <= len(lines):
            m = _SUPPRESS_RE.search(lines[ln - 1])
            if m is None:
                continue
            if ln != c.location.start_line and not _is_comment_line(lines[ln - 1]):
                continue
            ids = m.group(1)
            if ids is None:
                return True
            wanted = {part.strip() for part in ids.decode().split(",")}
            if c.id in wanted or c.seed.pattern_id in wanted:
                return True
    return False


def _is_comment_line(line: bytes) -> bool:
    stripped = line.strip()
    return stripped.startswith((b"#", b"//", b"/*", b"*", b"--"))


def with_confidence(c: Candidate, confidence: float) -> Candidate:
    return replace(c, confidence=confidence)


def lang_of(path: str) -> Lang | None:
    spec = spec_for_path(path)
    return get_lang(spec.name) if spec else None
