"""Shared helpers for the test suite."""

from __future__ import annotations

from siblint.langs import get_lang
from siblint.match import Match, MatchOptions, find_matches
from siblint.pattern import GeneralizeOptions, Pattern, generalize
from siblint.tree import FlatTree, parse
from siblint.treediff import Edit, extract_edits, match_trees


def tree(lang: str, src: str) -> FlatTree:
    return parse(get_lang(lang), src.encode())


def edits(lang: str, before: str, after: str) -> tuple[FlatTree, FlatTree, list[Edit]]:
    t1, t2 = tree(lang, before), tree(lang, after)
    return t1, t2, extract_edits(t1, t2, match_trees(t1, t2))


def patterns(
    lang: str, before: str, after: str, opts: GeneralizeOptions | None = None
) -> tuple[FlatTree, FlatTree, list[Pattern]]:
    t1, t2, es = edits(lang, before, after)
    out = []
    for e in es:
        pat = generalize(get_lang(lang), "seed", t1, t2, e, opts or GeneralizeOptions())
        if not isinstance(pat, str):
            out.append(pat)
    return t1, t2, out


def one_pattern(lang: str, before: str, after: str) -> tuple[FlatTree, FlatTree, Pattern]:
    t1, t2, pats = patterns(lang, before, after)
    assert len(pats) == 1, [p.rendered for p in pats]
    return t1, t2, pats[0]


def matches(pat: Pattern, t: FlatTree, **kw: bool) -> list[Match]:
    return find_matches(pat, t, MatchOptions(**kw))  # type: ignore[arg-type]


def seed_match(pat: Pattern, t1: FlatTree, ms: list[Match]) -> Match | None:
    for m in ms:
        if t1.start[m.parent] == pat.seed_parent_start and m.lo == pat.seed_lo:
            return m
    return None
