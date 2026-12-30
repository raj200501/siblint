"""Go adapter."""

from __future__ import annotations

import tree_sitter_go

from siblint.langs import LanguageSpec

SPECS = (
    LanguageSpec(
        name="go",
        extensions=(".go",),
        grammar=tree_sitter_go.language,
        identifier_kinds=frozenset(
            {
                "identifier",
                "field_identifier",
                "type_identifier",
                "package_identifier",
                "label_name",
            }
        ),
        literal_kinds=frozenset(
            {
                "int_literal",
                "float_literal",
                "imaginary_literal",
                "rune_literal",
                "interpreted_string_literal",
                "raw_string_literal",
            }
        ),
        atomic_kinds=frozenset({"interpreted_string_literal", "raw_string_literal"}),
        scope_kinds=frozenset({"function_declaration", "method_declaration", "func_literal"}),
    ),
)
