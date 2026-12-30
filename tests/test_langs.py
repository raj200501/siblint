from __future__ import annotations

import pytest

from siblint.langs import (
    CLS_IDENT,
    CLS_LITERAL,
    all_specs,
    get_lang,
    lang_for_path,
    language_names,
    spec_for_path,
)
from siblint.parity import _EXTRACTORS
from siblint.tree import parse

SPECS = {spec.name: spec for spec in all_specs()}


def test_registry_is_consistent() -> None:
    assert tuple(SPECS) == language_names()
    seen: dict[str, str] = {}
    for spec in SPECS.values():
        for ext in spec.extensions:
            assert ext.startswith(".")
            assert ext == ext.lower()
            assert ext not in seen, f"{ext} claimed by {seen.get(ext)} and {spec.name}"
            seen[ext] = spec.name
    assert spec_for_path("dir.with.dots/Mod.PY") is SPECS["python"]
    assert spec_for_path("x.d.ts") is SPECS["typescript"]
    assert spec_for_path("Makefile") is None
    assert lang_for_path("no_extension") is None


@pytest.mark.parametrize("name", sorted(SPECS))
def test_every_kind_named_by_an_adapter_exists_in_its_grammar(name: str) -> None:
    spec = SPECS[name]
    lang = get_lang(name)
    for group in (
        spec.identifier_kinds,
        spec.literal_kinds,
        spec.atomic_kinds,
        spec.interpolation_kinds,
        spec.scope_kinds,
        spec.extra_dropped,
    ):
        for kind in group:
            assert lang.kind_id(kind) >= 0, f"{name}: unknown node kind {kind!r}"
    # identifiers and literals do not overlap
    assert not (spec.identifier_kinds & spec.literal_kinds)
    for kind in _EXTRACTORS.get(name, {}):
        assert lang.kind_id(kind) >= 0, f"{name}: unknown enumeration kind {kind!r}"


def test_lang_objects_are_cached_and_fingerprinted() -> None:
    assert get_lang("python") is get_lang("python")
    prints = {get_lang(name).fingerprint() for name in SPECS}
    assert len(prints) == len(SPECS)


CLASSIFIED = [
    ("python", "total = price * 3 + rate('x')\n", {"total", "price", "rate"}, {"3", "'x'"}),
    ("javascript", "const a = obj.field + 2 + `t`;\n", {"a", "obj", "field"}, {"2", "`t`"}),
    (
        "typescript",
        "let n: number = (v as Item).size;\n",
        {"n", "number", "v", "Item", "size"},
        set(),
    ),
    ("tsx", 'const e = <b title="t">text</b>;\n', {"e", "b", "title"}, {'"t"', "text"}),
    (
        "go",
        "package p\nfunc f(a T) int { return a.b + 1 }\n",
        {"p", "f", "a", "T", "int", "b"},
        {"1"},
    ),
    ("rust", "fn f(a: &T) -> u8 { a.b + 1 }\n", {"f", "a", "T", "u8", "b"}, {"1"}),
]


@pytest.mark.parametrize(("name", "src", "idents", "literals"), CLASSIFIED)
def test_identifier_and_literal_classification(
    name: str, src: str, idents: set[str], literals: set[str]
) -> None:
    tree = parse(get_lang(name), src.encode())
    assert tree.error_count == 0
    found_idents = {tree.text(i) for i in range(len(tree)) if tree.cls[i] == CLS_IDENT}
    found_literals = {
        tree.text(i) for i in range(len(tree)) if tree.is_leaf(i) and tree.cls[i] == CLS_LITERAL
    }
    assert found_idents == idents
    assert found_literals >= literals


def test_keyword_constants_stay_concrete() -> None:
    # None/True/False, nil, null: never holes, so `x is None` cannot match `x is y`
    for name, src, word in [
        ("python", "x = None\n", "None"),
        ("go", "package p\nvar x = nil\n", "nil"),
        ("javascript", "x = null;\n", "null"),
        ("rust", "fn f(&self) {}\n", "self"),
    ]:
        tree = parse(get_lang(name), src.encode())
        (node,) = [i for i in range(len(tree)) if tree.is_leaf(i) and tree.text(i) == word]
        assert tree.cls[node] not in (CLS_IDENT, CLS_LITERAL)
