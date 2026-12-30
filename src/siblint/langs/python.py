"""Python adapter."""

from __future__ import annotations

import tree_sitter_python

from siblint.langs import LanguageSpec

SPECS = (
    LanguageSpec(
        name="python",
        extensions=(".py", ".pyi"),
        grammar=tree_sitter_python.language,
        identifier_kinds=frozenset({"identifier"}),
        literal_kinds=frozenset({"integer", "float", "string", "string_content"}),
        atomic_kinds=frozenset({"string", "string_content"}),
        interpolation_kinds=frozenset({"interpolation"}),
        scope_kinds=frozenset({"function_definition", "class_definition", "lambda"}),
        comment_prefixes=("#",),
    ),
)
