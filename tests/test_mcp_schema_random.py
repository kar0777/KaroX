"""Random schemas are always taken."""

from __future__ import annotations

import random

from tests.mcp_schema_kit import UNIONS, gemini_refuses, refused

from karox6.mcp.schema import portable
from karox6.providers.gemini import _schema


def odd_schema(r, depth=0):
    """A schema as nobody should write it."""
    node = {}
    for key in r.sample(ODD_KEYS, r.randint(0, 6)):
        if key in (*UNIONS, "prefixItems"):
            node[key] = (
                [odd_schema(r, depth + 1) for _ in range(r.randint(0, 3))] if depth < 4 else []
            )
        elif key in ("properties", "$defs", "definitions"):
            names = r.sample(
                ["a", "b", "$c", "d e", "", "id", "type", "\u00fc" * 70], r.randint(0, 4)
            )
            node[key] = {n: odd_schema(r, depth + 1) if depth < 4 else {} for n in names}
        elif key in ("items", "additionalProperties", "not", "if", "then", "else"):
            some = odd_schema(r, depth + 1) if depth < 4 else {}
            node[key] = r.choice([some, some, True, False, None, [some, {}]])
        else:
            node[key] = r.choice(
                ODD_VALUES.get(key, [None, 1, "x", [], {}, True, 1e300, float("nan")])
            )
    return node


ODD_KEYS = [
    *(*UNIONS, "prefixItems", "properties", "properties", "$defs", "definitions", "items"),
    *("additionalProperties", "not", "if", "then", "else", "type", "type", "type", "required"),
    *("enum", "const", "$ref", "exclusiveMinimum", "minimum", "pattern", "description", "format"),
    *("$schema", "nullable", "maxItems", "default"),
]
ODD_VALUES = {
    "type": [
        "object",
        "object",
        "array",
        "string",
        ["array", "null"],
        "any",
        "INTEGER",
        None,
        5,
        [],
    ],
    "required": [["a"], ["a", "a", "zz"], True, None, [1], "a"],
    "enum": [[], ["x", ""], [1, None], [True, 1], None, "x"],
    "$ref": ["#", "#/$defs/a", "#/definitions/b", "#/nowhere", "http://x/y", None, "#/anyOf/0"],
    "pattern": ["^a$", "[", "\\p{L}+", None, 3],
    "exclusiveMinimum": [True, False, 0, 2**70],
}


def test_random_schemas_are_always_taken():
    r = random.Random(5)
    for _ in range(3000):
        given = odd_schema(r)
        sent, own, _ = portable(given)
        assert refused(sent) is None, given
        assert set(own) <= set(sent["properties"])
        assert gemini_refuses(_schema(sent)) is None, given
        assert portable(sent)[0] == sent, given
