"""JavaScript, TypeScript and TSX adapters."""

from __future__ import annotations

import tree_sitter_javascript
import tree_sitter_typescript

from siblint.langs import LanguageSpec

_IDENTIFIERS = frozenset(
    {
        "identifier",
        "property_identifier",
        "private_property_identifier",
        "shorthand_property_identifier",
        "shorthand_property_identifier_pattern",
        "statement_identifier",
        "type_identifier",
        "predefined_type",
    }
)
_LITERALS = frozenset({"number", "string", "template_string", "string_fragment", "regex"})
_ATOMIC = frozenset({"string", "template_string", "regex", "predefined_type"})
_INTERPOLATION = frozenset({"template_substitution"})
_SCOPES = frozenset(
    {
        "function_declaration",
        "function_expression",
        "generator_function_declaration",
        "generator_function",
        "arrow_function",
        "method_definition",
        "class_declaration",
        "class",
        "abstract_class_declaration",
    }
)

SPECS = (
    LanguageSpec(
        name="javascript",
        extensions=(".js", ".jsx", ".mjs", ".cjs"),
        grammar=tree_sitter_javascript.language,
        identifier_kinds=_IDENTIFIERS,
        literal_kinds=_LITERALS,
        atomic_kinds=_ATOMIC,
        interpolation_kinds=_INTERPOLATION,
        scope_kinds=_SCOPES,
    ),
    LanguageSpec(
        name="typescript",
        extensions=(".ts", ".mts", ".cts"),
        grammar=tree_sitter_typescript.language_typescript,
        identifier_kinds=_IDENTIFIERS,
        literal_kinds=_LITERALS,
        atomic_kinds=_ATOMIC,
        interpolation_kinds=_INTERPOLATION,
        scope_kinds=_SCOPES,
    ),
    LanguageSpec(
        name="tsx",
        extensions=(".tsx",),
        grammar=tree_sitter_typescript.language_tsx,
        identifier_kinds=_IDENTIFIERS,
        literal_kinds=_LITERALS,
        atomic_kinds=_ATOMIC,
        interpolation_kinds=_INTERPOLATION,
        scope_kinds=_SCOPES,
    ),
)
