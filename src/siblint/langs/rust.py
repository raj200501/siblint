"""Rust adapter."""

from __future__ import annotations

import tree_sitter_rust

from siblint.langs import LanguageSpec

SPECS = (
    LanguageSpec(
        name="rust",
        extensions=(".rs",),
        grammar=tree_sitter_rust.language,
        identifier_kinds=frozenset(
            {
                "identifier",
                "field_identifier",
                "type_identifier",
                "shorthand_field_identifier",
                "primitive_type",
                "lifetime",
                "metavariable",
            }
        ),
        literal_kinds=frozenset(
            {
                "integer_literal",
                "float_literal",
                "string_literal",
                "raw_string_literal",
                "char_literal",
            }
        ),
        atomic_kinds=frozenset({"string_literal", "raw_string_literal", "lifetime"}),
        scope_kinds=frozenset(
            {"function_item", "closure_expression", "impl_item", "trait_item", "mod_item"}
        ),
    ),
)
