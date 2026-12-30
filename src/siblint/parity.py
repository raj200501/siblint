"""Enumeration parity: parallel key sets that a diff left out of step.

An *enumeration site* is a construct that lists the members of some family:
the arms of a ``match``/``switch``, the tests of an ``if``/``elif`` chain over
one subject (equality, membership or ``isinstance``/``instanceof`` tests), the
keys of a dict/object/map literal, or the members of an enum definition.

When a diff adds or removes a key at one site, every other site whose keys
overlap strongly with that site's *previous* key set belongs to the same
family.  A site that lacks an added key, or still carries a removed one, has
diverged and is reported.  Sites with a default arm are reported with reduced
confidence, because a default often makes the omission deliberate.

This analysis is independent of the structural pattern search and has no
transplant: siblint cannot know what the missing arm should do.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from siblint.langs import get_lang, spec_for_path
from siblint.model import ANALYSIS_PARITY, Candidate, Location, Seed
from siblint.tree import FlatTree, parse

if TYPE_CHECKING:
    from siblint.api import ChangeLike, Config
    from siblint.search import Corpus

__all__ = ["EnumSite", "enum_sites", "parity_candidates"]

_MIN_KEYS = 2
_MIN_OVERLAP = 0.6
_MAX_KEY_LEN = 80
_SIMPLE_PATH = re.compile(r"^[\w$]+(?:(?:\.|::)[\w$]+)+$")


@dataclass(frozen=True)
class EnumSite:
    construct: str  # "match", "switch", "if-chain", "keys", "enum"
    subject: str
    keys: tuple[str, ...]
    has_default: bool
    node: int
    start: int
    end: int


def _norm_key(tree: FlatTree, n: int) -> str | None:
    text = "".join(tree.text(n).split())
    if not text or len(text) > _MAX_KEY_LEN:
        return None
    if len(text) >= 2 and text[0] in "\"'`" and text[-1] == text[0]:
        text = text[1:-1]
    elif len(text) >= 3 and text[0] in "rbuRBU" and text[1] in "\"'" and text[-1] == text[1]:
        text = text[2:-1]
    elif _SIMPLE_PATH.match(text):
        text = re.split(r"\.|::", text)[-1]
    return text or None


def _field(tree: FlatTree, n: int, name: str) -> int:
    for c in tree.children(n):
        if tree.field_name(c) == name:
            return c
    return -1


def _kids(tree: FlatTree, n: int, *kinds: str) -> list[int]:
    return [c for c in tree.children(n) if tree.kind_name(c) in kinds]


def _named_kids(tree: FlatTree, n: int) -> list[int]:
    named = tree.lang.kind_named
    return [c for c in tree.children(n) if named[tree.kind[c]]]


def _unparen(tree: FlatTree, n: int) -> int:
    while n >= 0 and tree.kind_name(n) == "parenthesized_expression":
        inner = _named_kids(tree, n)
        if len(inner) != 1:
            break
        n = inner[0]
    return n


def _site(
    tree: FlatTree, n: int, construct: str, subject: str, keys: list[str | None], default: bool
) -> EnumSite | None:
    clean = tuple(dict.fromkeys(k for k in keys if k))
    if len(clean) < _MIN_KEYS:
        return None
    return EnumSite(construct, subject, clean, default, n, tree.start[n], tree.end[n])


# -- per-construct extractors ----------------------------------------------


def _pattern_keys(tree: FlatTree, n: int, keys: list[str | None]) -> bool:
    """Collect keys of a match/case pattern; returns True for a wildcard."""
    name = tree.kind_name(n)
    if name in ("case_pattern", "match_pattern"):
        wild = False
        for c in tree.children(n):
            wild = _pattern_keys(tree, c, keys) or wild
        return wild
    if name in ("union_pattern", "or_pattern"):
        wild = False
        for c in _named_kids(tree, n):
            wild = _pattern_keys(tree, c, keys) or wild
        return wild
    if name == "_":
        return True
    if name in ("tuple_struct_pattern", "struct_pattern", "class_pattern"):
        head = _field(tree, n, "type")
        if head < 0:
            named = _named_kids(tree, n)
            head = named[0] if named else -1
        if head >= 0:
            keys.append(_norm_key(tree, head))
        return False
    if tree.lang.kind_named[tree.kind[n]]:
        keys.append(_norm_key(tree, n))
    return False


def _py_match(tree: FlatTree, n: int) -> EnumSite | None:
    body = _field(tree, n, "body")
    subject = _field(tree, n, "subject")
    if body < 0:
        return None
    keys: list[str | None] = []
    default = False
    for clause in _kids(tree, body, "case_clause"):
        for pat in _kids(tree, clause, "case_pattern"):
            default = _pattern_keys(tree, pat, keys) or default
    return _site(tree, n, "match", tree.text(subject) if subject >= 0 else "", keys, default)


def _rust_match(tree: FlatTree, n: int) -> EnumSite | None:
    body = _field(tree, n, "body")
    subject = _field(tree, n, "value")
    if body < 0:
        return None
    keys: list[str | None] = []
    default = False
    for arm in _kids(tree, body, "match_arm"):
        pat = _field(tree, arm, "pattern")
        if pat >= 0:
            default = _pattern_keys(tree, pat, keys) or default
    return _site(tree, n, "match", tree.text(subject) if subject >= 0 else "", keys, default)


def _js_switch(tree: FlatTree, n: int) -> EnumSite | None:
    body = _field(tree, n, "body")
    subject = _unparen(tree, _field(tree, n, "value"))
    if body < 0:
        return None
    keys: list[str | None] = []
    for case in _kids(tree, body, "switch_case"):
        value = _field(tree, case, "value")
        if value >= 0:
            keys.append(_norm_key(tree, value))
    default = bool(_kids(tree, body, "switch_default"))
    return _site(tree, n, "switch", tree.text(subject) if subject >= 0 else "", keys, default)


def _go_switch(tree: FlatTree, n: int) -> EnumSite | None:
    subject = _field(tree, n, "value")
    keys: list[str | None] = []
    for case in _kids(tree, n, "expression_case"):
        value = _field(tree, case, "value")
        if value >= 0:
            keys.extend(_norm_key(tree, c) for c in _named_kids(tree, value))
    for case in _kids(tree, n, "type_case"):
        keys.extend(_norm_key(tree, c) for c in tree.children(case) if tree.field_name(c) == "type")
    default = bool(_kids(tree, n, "default_case"))
    return _site(tree, n, "switch", tree.text(subject) if subject >= 0 else "", keys, default)


def _pairs(tree: FlatTree, n: int) -> EnumSite | None:
    keys: list[str | None] = []
    for c in tree.children(n):
        name = tree.kind_name(c)
        if name in ("pair", "keyed_element"):
            key = _field(tree, c, "key")
            if key >= 0:
                keys.append(_norm_key(tree, key))
        elif name == "shorthand_property_identifier":
            keys.append(_norm_key(tree, c))
        elif name == "method_definition":
            key = _field(tree, c, "name")
            if key >= 0:
                keys.append(_norm_key(tree, key))
    return _site(tree, n, "keys", "", keys, False)


def _enum_members(tree: FlatTree, n: int) -> EnumSite | None:
    name = tree.kind_name(n)
    keys: list[str | None] = []
    title = _field(tree, n, "name")
    body = _field(tree, n, "body")
    if name == "class_definition":
        bases = _field(tree, n, "superclasses")
        if (
            bases < 0
            or body < 0
            or ("Enum" not in tree.text(bases) and "Flag" not in tree.text(bases))
        ):
            return None
        for stmt in _kids(tree, body, "expression_statement"):
            for assign in _kids(tree, stmt, "assignment"):
                left = _field(tree, assign, "left")
                if left >= 0 and tree.is_leaf(left):
                    keys.append(_norm_key(tree, left))
    elif name == "enum_item" and body >= 0:
        for variant in _kids(tree, body, "enum_variant"):
            key = _field(tree, variant, "name")
            if key >= 0:
                keys.append(_norm_key(tree, key))
    elif name == "enum_declaration" and body >= 0:
        for c in tree.children(body):
            if tree.field_name(c) == "name":
                keys.append(_norm_key(tree, c))
            elif tree.kind_name(c) == "enum_assignment":
                key = _field(tree, c, "name")
                if key >= 0:
                    keys.append(_norm_key(tree, key))
    elif name == "const_declaration":
        for spec in _kids(tree, n, "const_spec"):
            for c in tree.children(spec):
                if tree.field_name(c) == "name":
                    keys.append(_norm_key(tree, c))
    return _site(tree, n, "enum", tree.text(title) if title >= 0 else "", keys, False)


_EQ_OPS = {"==", "===", "is"}


def _test_keys(tree: FlatTree, cond: int) -> tuple[str, list[str | None]] | None:
    """Subject and keys tested by one condition of an if-chain."""
    cond = _unparen(tree, cond)
    if cond < 0:
        return None
    name = tree.kind_name(cond)
    kids = tree.children(cond)
    if name in ("comparison_operator", "binary_expression") and len(kids) == 3:
        left, op, right = kids
        op_text = tree.text(op)
        if op_text in _EQ_OPS:
            if tree.kind_name(left) == "unary_expression" and tree.text(left).startswith("typeof"):
                return tree.text(left), [_norm_key(tree, right)]
            return tree.text(left), [_norm_key(tree, right)]
        if op_text == "instanceof":
            return tree.text(left), [_norm_key(tree, right)]
        if op_text == "in" and tree.kind_name(right) in ("tuple", "list", "set"):
            return tree.text(left), [_norm_key(tree, c) for c in _named_kids(tree, right)]
        return None
    if name == "call":
        fn = _field(tree, cond, "function")
        args = _field(tree, cond, "arguments")
        if fn >= 0 and args >= 0 and tree.text(fn) == "isinstance":
            parts = _named_kids(tree, args)
            if len(parts) == 2:
                target = parts[1]
                if tree.kind_name(target) == "tuple":
                    return tree.text(parts[0]), [
                        _norm_key(tree, c) for c in _named_kids(tree, target)
                    ]
                return tree.text(parts[0]), [_norm_key(tree, target)]
    return None


def _if_chain(tree: FlatTree, n: int) -> EnumSite | None:
    parent = tree.parent[n]
    if parent >= 0 and tree.kind_name(parent) == "else_clause":
        return None  # counted as part of the enclosing chain
    subject: str | None = None
    keys: list[str | None] = []
    default = False
    node = n
    while node >= 0:
        cond = _field(tree, node, "condition")
        got = _test_keys(tree, cond) if cond >= 0 else None
        if got is None or (subject is not None and got[0] != subject):
            return None
        subject = got[0]
        keys.extend(got[1])
        nxt = -1
        for c in tree.children(node):
            cname = tree.kind_name(c)
            if tree.field_name(c) != "alternative":
                continue
            if cname == "elif_clause":
                cond = _field(tree, c, "condition")
                got = _test_keys(tree, cond) if cond >= 0 else None
                if got is None or got[0] != subject:
                    return None
                keys.extend(got[1])
            elif cname == "else_clause":
                inner = _kids(tree, c, "if_statement")
                if inner:
                    nxt = inner[0]
                else:
                    default = True
            elif cname == "if_statement":
                nxt = c
            else:
                default = True
        node = nxt
    return _site(tree, n, "if-chain", subject or "", keys, default)


_Extractor = Callable[[FlatTree, int], "EnumSite | None"]

_JS: dict[str, _Extractor] = {
    "switch_statement": _js_switch,
    "object": _pairs,
    "if_statement": _if_chain,
}
_TS: dict[str, _Extractor] = {**_JS, "enum_declaration": _enum_members}

_EXTRACTORS: dict[str, dict[str, _Extractor]] = {
    "python": {
        "match_statement": _py_match,
        "dictionary": _pairs,
        "if_statement": _if_chain,
        "class_definition": _enum_members,
    },
    "javascript": _JS,
    "typescript": _TS,
    "tsx": _TS,
    "go": {
        "expression_switch_statement": _go_switch,
        "type_switch_statement": _go_switch,
        "literal_value": _pairs,
        "const_declaration": _enum_members,
        "if_statement": _if_chain,
    },
    "rust": {
        "match_expression": _rust_match,
        "enum_item": _enum_members,
    },
}


def enum_sites(tree: FlatTree) -> list[EnumSite]:
    """All enumeration sites of ``tree`` with at least two keys."""
    table = _EXTRACTORS.get(tree.lang.name)
    if not table:
        return []
    lang = tree.lang
    wanted = {lang.kind_id(name): fn for name, fn in table.items() if lang.kind_id(name) >= 0}
    out: list[EnumSite] = []
    kind = tree.kind
    for i in range(len(kind)):
        fn = wanted.get(kind[i])
        if fn is not None:
            site = fn(tree, i)
            if site is not None:
                out.append(site)
    return out


# -- analysis ---------------------------------------------------------------


@dataclass(frozen=True)
class _Change:
    path: str
    construct: str
    family: frozenset[str]
    added: tuple[str, ...]
    removed: tuple[str, ...]
    before: EnumSite
    after: EnumSite
    line: int
    end_line: int


def _key_changes(path: str, t1: FlatTree, t2: FlatTree) -> list[_Change]:
    before = enum_sites(t1)
    after = enum_sites(t2)
    used: set[int] = set()
    out: list[_Change] = []
    for a in after:
        best = -1
        best_sim = 0.0
        sa = set(a.keys)
        for i, b in enumerate(before):
            if i in used or b.construct != a.construct:
                continue
            sb = set(b.keys)
            sim = len(sa & sb) / len(sa | sb)
            if b.subject == a.subject:
                sim += 0.01
            if sim > best_sim:
                best, best_sim = i, sim
        if best < 0 or best_sim < 0.5:
            continue
        used.add(best)
        b = before[best]
        sb = set(b.keys)
        added = tuple(k for k in a.keys if k not in sb)
        removed = tuple(k for k in b.keys if k not in sa)
        if not added and not removed:
            continue
        first = t1.line_of_byte(b.start)
        last = t1.line_of_byte(max(b.start, b.end - 1))
        out.append(_Change(path, a.construct, frozenset(sb), added, removed, b, a, first, last))
    return out


# How a message names a construct: "this mapping lacks `X`".
_NOUN = {"keys": "mapping", "if-chain": "if/elif chain"}


def parity_candidates(
    corpus: Corpus,
    changes: Iterable[ChangeLike],
    covered: dict[str, tuple[tuple[int, int], ...]],
    cfg: Config,
) -> list[Candidate]:
    """Report enumeration sites that diverge from a key set the diff changed."""
    from siblint.api import _overlaps, _proximity, candidate_id, parity_scale

    out: list[Candidate] = []
    trees: dict[str, FlatTree | None] = {}
    for ch in changes:
        spec = spec_for_path(ch.path)
        if spec is None or spec.name not in _EXTRACTORS:
            continue
        if max(len(ch.before), len(ch.after)) > cfg.max_file_size:
            continue
        lang = get_lang(spec.name)
        t1 = parse(lang, ch.before)
        t2 = parse(lang, ch.after)
        for change in _key_changes(ch.path, t1, t2):
            pattern_id = hashlib.sha256(
                "|".join(
                    [
                        change.construct,
                        ",".join(sorted(change.family)),
                        ",".join(change.added),
                        ",".join(change.removed),
                    ]
                ).encode()
            ).hexdigest()[:12]
            shown = ", ".join(sorted(change.family)[:8])
            seed = Seed(
                path=ch.old_path,
                start_line=change.line,
                end_line=change.end_line,
                before="{" + ", ".join(change.before.keys) + "}",
                after="{" + ", ".join(change.after.keys) + "}",
                pattern=f"{change.construct} over {{{shown}}}",
                replacement=" ".join(
                    [*(f"+{k}" for k in change.added), *(f"-{k}" for k in change.removed)]
                ),
                pattern_id=pattern_id,
            )
            for path in corpus.enum_paths(lang.name, change.family):
                if path not in trees:
                    trees[path] = corpus.tree(lang, path)
                tree = trees[path]
                if tree is None:
                    continue
                ranges = covered.get(path, ())
                for site in enum_sites(tree):
                    keys = set(site.keys)
                    shared = keys & change.family
                    if len(shared) < _MIN_KEYS:
                        continue
                    if len(shared) / min(len(keys), len(change.family)) < _MIN_OVERLAP:
                        continue
                    missing = [k for k in change.added if k not in keys]
                    stale = [k for k in change.removed if k in keys]
                    if not missing and not stale:
                        continue
                    first = tree.line_of_byte(site.start)
                    last = tree.line_of_byte(max(site.start, site.end - 1))
                    if ranges and _overlaps(ranges, first, last):
                        continue
                    jaccard = len(shared) / len(keys | change.family)
                    conf = min(0.95, 0.2 + 0.7 * jaccard)
                    if site.has_default and not stale:
                        conf *= 0.6
                    # The hand-set score, then the one fitted factor that turns
                    # it into a hit rate (see bench/CALIBRATION.md).
                    raw = min(0.95, conf + 0.05 * _proximity(path, ch.path))
                    conf = raw if cfg.hand_set_weights else min(1.0, raw * parity_scale())
                    parts = []
                    if missing:
                        parts.append("lacks " + ", ".join(f"`{k}`" for k in missing))
                    if stale:
                        parts.append("still has " + ", ".join(f"`{k}`" for k in stale))
                    snippet = tree.src[site.start : site.end].decode("utf-8", "replace")
                    noun = _NOUN.get(site.construct, site.construct)
                    evidence = [
                        f"shares {len(shared)} of {len(change.family)} keys with the "
                        f"{change.construct} changed at {ch.old_path}:{change.line}",
                        f"key-set overlap (Jaccard) {jaccard:.2f}",
                    ]
                    if site.has_default:
                        evidence.append("has a default arm, so the omission may be deliberate")
                    out.append(
                        Candidate(
                            id=candidate_id(ANALYSIS_PARITY, pattern_id, path, snippet, 0),
                            analysis=ANALYSIS_PARITY,
                            location=Location(
                                path=path,
                                start_line=first,
                                end_line=last,
                                start_col=tree.column(site.start),
                                end_col=tree.column(site.end),
                                start_byte=site.start,
                                end_byte=site.end,
                            ),
                            snippet=snippet,
                            confidence=conf,
                            message=f"enumeration parity: this {noun} {' and '.join(parts)}",
                            seed=seed,
                            evidence=tuple(evidence),
                            features={
                                "key_overlap": jaccard,
                                "shared_keys": float(len(shared)),
                                "has_default": 1.0 if site.has_default else 0.0,
                                "score": raw,
                            },
                        )
                    )
    return out
