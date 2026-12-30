"""JavaScript, TypeScript and TSX adapters."""

from __future__ import annotations

import tree_sitter_javascript
import tree_sitter_typescript

from siblint.langs import LanguageSpec

_JS_IDENTIFIERS = frozenset(
    {
        "identifier",
        "property_identifier",
        "private_property_identifier",
        "shorthand_property_identifier",
        "shorthand_property_identifier_pattern",
        "statement_identifier",
    }
)
_TS_IDENTIFIERS = _JS_IDENTIFIERS | {"type_identifier", "predefined_type"}

_LITERALS = frozenset({"number", "string", "template_string", "string_fragment", "regex"})
# Text between JSX tags is content, like a string literal.
_JSX_LITERALS = _LITERALS | {"jsx_text", "html_character_reference"}

_JS_ATOMIC = frozenset({"string", "template_string", "regex"})
_TS_ATOMIC = _JS_ATOMIC | {"predefined_type"}
_INTERPOLATION = frozenset({"template_substitution"})

_JS_SCOPES = frozenset(
    {
        "function_declaration",
        "function_expression",
        "generator_function_declaration",
        "generator_function",
        "arrow_function",
        "method_definition",
        "class_declaration",
        "class",
    }
)
_TS_SCOPES = _JS_SCOPES | {"abstract_class_declaration"}

SPECS = (
    LanguageSpec(
        name="javascript",
        extensions=(".js", ".jsx", ".mjs", ".cjs"),
        grammar=tree_sitter_javascript.language,
        identifier_kinds=_JS_IDENTIFIERS,
        literal_kinds=_JSX_LITERALS,
        atomic_kinds=_JS_ATOMIC,
        interpolation_kinds=_INTERPOLATION,
        scope_kinds=_JS_SCOPES,
    ),
    LanguageSpec(
        name="typescript",
        extensions=(".ts", ".mts", ".cts"),
        grammar=tree_sitter_typescript.language_typescript,
        identifier_kinds=_TS_IDENTIFIERS,
        literal_kinds=_LITERALS,
        atomic_kinds=_TS_ATOMIC,
        interpolation_kinds=_INTERPOLATION,
        scope_kinds=_TS_SCOPES,
    ),
    LanguageSpec(
        name="tsx",
        extensions=(".tsx",),
        grammar=tree_sitter_typescript.language_tsx,
        identifier_kinds=_TS_IDENTIFIERS,
        literal_kinds=_JSX_LITERALS,
        atomic_kinds=_TS_ATOMIC,
        interpolation_kinds=_INTERPOLATION,
        scope_kinds=_TS_SCOPES,
    ),
)
