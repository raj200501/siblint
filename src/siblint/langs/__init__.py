"""Language adapters.

A language is described by a :class:`LanguageSpec`: a tree-sitter grammar plus a
few sets of node kinds that tell the rest of siblint which leaves are names,
which are literals, and where scopes begin.  Everything else in the pipeline
(tree building, diffing, generalization, matching, transplanting) is
language-independent and works on :class:`siblint.tree.FlatTree`.

Adding a language means adding one module that defines a ``SPEC`` and listing
it in ``_SPEC_MODULES`` below; see the "How to add a language" section of the
README.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING

from tree_sitter import Language, Parser

if TYPE_CHECKING:
    from siblint.parity import EnumSite
    from siblint.tree import FlatTree

# Leaf classes.  Internal nodes are CLS_INTERNAL; leaves are one of the others.
CLS_INTERNAL = 0
CLS_IDENT = 1  # a user-chosen name: may become a typed hole
CLS_LITERAL = 2  # a number/string/char literal: may become a typed hole
CLS_TOKEN = 3  # operator, keyword or language constant: always concrete

# Anonymous punctuation that carries no information beyond the tree shape.
# Every other anonymous token (operators, keywords) is kept, because it is the
# only thing that distinguishes ``a < b`` from ``a <= b``.
DROPPED_PUNCTUATION = frozenset({"(", ")", "[", "]", "{", "}", ",", ";", "."})

ERROR_KIND = "ERROR"


@dataclass(frozen=True)
class LanguageSpec:
    """Static description of one language."""

    name: str
    extensions: tuple[str, ...]
    grammar: Callable[[], object]
    #: Leaf kinds whose text is a user-chosen name.
    identifier_kinds: frozenset[str]
    #: Leaf (or atomic) kinds that are number/string/char literals.
    literal_kinds: frozenset[str]
    #: Non-leaf kinds collapsed into a single leaf unless they contain an
    #: interpolation (plain string literals whose children are fragments).
    atomic_kinds: frozenset[str] = frozenset()
    #: Kinds that mark an interpolation inside an otherwise atomic node.
    interpolation_kinds: frozenset[str] = frozenset()
    #: Kinds that open a function/class-like scope; the context ring stops here.
    scope_kinds: frozenset[str] = frozenset()
    #: Extra anonymous tokens to drop for this language.
    extra_dropped: frozenset[str] = frozenset()
    #: Prefixes that start a line comment (used for suppression comments).
    comment_prefixes: tuple[str, ...] = ("//",)
    #: Extractor for enumeration sites (match/switch, key literals, ...).
    enum_extractor: Callable[[FlatTree], list[EnumSite]] | None = field(default=None, compare=False)


class Lang:
    """A :class:`LanguageSpec` bound to a loaded grammar.

    Kind sets are precomputed as per-kind-id lookup tables so that the tree
    builder's inner loop only does list indexing.
    """

    def __init__(self, spec: LanguageSpec) -> None:
        self.spec = spec
        self.name = spec.name
        self.ts = Language(spec.grammar())
        self.parser = Parser(self.ts)
        n = self.ts.node_kind_count
        names: list[str] = []
        named: list[bool] = []
        for i in range(n):
            names.append(self.ts.node_kind_for_id(i) or "")
            named.append(bool(self.ts.node_kind_is_named(i)))
        # tree-sitter gives aliased symbols distinct ids with the same visible
        # name; fold them so that kind equality means "same visible kind".
        first: dict[tuple[str, bool], int] = {}
        canon: list[int] = []
        for i in range(n):
            canon.append(first.setdefault((names[i], named[i]), i))
        # One extra id for ERROR nodes (tree-sitter reports them as 65535).
        self.error_id = n
        names.append(ERROR_KIND)
        named.append(True)
        canon.append(n)
        self.kind_names = names
        self.kind_named = named
        self.canon = canon
        self.n_kinds = n + 1

        dropped = DROPPED_PUNCTUATION | spec.extra_dropped
        self.drop = [(not named[i]) and names[i] in dropped for i in range(n + 1)]
        self.leaf_cls = [CLS_TOKEN] * (n + 1)
        for i in range(n + 1):
            if not named[i]:
                continue
            if names[i] in spec.identifier_kinds:
                self.leaf_cls[i] = CLS_IDENT
            elif names[i] in spec.literal_kinds:
                self.leaf_cls[i] = CLS_LITERAL
        self.atomic = [named[i] and names[i] in spec.atomic_kinds for i in range(n + 1)]
        self.interp = [named[i] and names[i] in spec.interpolation_kinds for i in range(n + 1)]
        self.scope = [named[i] and names[i] in spec.scope_kinds for i in range(n + 1)]
        self.field_names: list[str | None] = [None]
        for i in range(1, self.ts.field_count + 1):
            self.field_names.append(self.ts.field_name_for_id(i))
        self._ids: dict[str, int] = {}
        for i in range(n + 1):
            if canon[i] == i and named[i]:
                self._ids.setdefault(names[i], i)
        for i in range(n + 1):
            if canon[i] == i and not named[i]:
                self._ids.setdefault(names[i], i)

    def kind_id(self, name: str) -> int:
        """Canonical id for a kind name (named kinds win over anonymous), or -1."""
        return self._ids.get(name, -1)

    def kind_ids(self, names: frozenset[str] | set[str] | tuple[str, ...]) -> frozenset[int]:
        return frozenset(i for i in (self.kind_id(n) for n in names) if i >= 0)

    def fingerprint(self) -> str:
        """Identifies the grammar build; part of the index cache key."""
        return f"{self.name}:{self.ts.abi_version}:{self.ts.node_kind_count}:{self.ts.field_count}"


_SPEC_MODULES = (
    "siblint.langs.python",
    "siblint.langs.javascript",
    "siblint.langs.go",
    "siblint.langs.rust",
)


@cache
def all_specs() -> tuple[LanguageSpec, ...]:
    specs: list[LanguageSpec] = []
    for modname in _SPEC_MODULES:
        mod = importlib.import_module(modname)
        specs.extend(mod.SPECS)
    return tuple(specs)


@cache
def _by_extension() -> dict[str, LanguageSpec]:
    table: dict[str, LanguageSpec] = {}
    for spec in all_specs():
        for ext in spec.extensions:
            table[ext] = spec
    return table


def language_names() -> tuple[str, ...]:
    return tuple(spec.name for spec in all_specs())


def spec_for_path(path: str) -> LanguageSpec | None:
    """Pick a language from a file name, or ``None`` if unsupported."""
    lowered = path.lower()
    dot = lowered.rfind(".")
    if dot < 0:
        return None
    # Longest extension first so that ".d.ts" style suffixes could be handled.
    return _by_extension().get(lowered[dot:])


@cache
def get_lang(name: str) -> Lang:
    for spec in all_specs():
        if spec.name == name:
            return Lang(spec)
    raise KeyError(f"unsupported language: {name}")


def lang_for_path(path: str) -> Lang | None:
    spec = spec_for_path(path)
    return get_lang(spec.name) if spec is not None else None
