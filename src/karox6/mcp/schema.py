"""Argument schemas of MCP tools in a form every model API takes.

A server may describe its arguments with all of JSON Schema. The APIs take less, and one
schema they refuse fails every request of the conversation, not only that tool. Seen with
real servers: ``{"type": "object"}`` without ``properties`` and an array without ``items``
(OpenAI), ``anyOf`` / ``oneOf`` / ``allOf`` at the top and property names such as ``$top``
(Anthropic), old drafts' ``exclusiveMinimum: true`` and ``items: [...]`` (Anthropic, Google),
regular expressions Python cannot read (OpenAI). What an API cannot be told is left out:
the server checks its arguments itself.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Iterator
from typing import Any

MAX_DEPTH = 40
MAX_VISITS = 2_000  # branches looked into for one tool
MAX_NUMBER = 2**53
_KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}
_TYPE_WORDS = {"int": "integer", "float": "number", "str": "string", "bool": "boolean"}
_UNIONS = ("anyOf", "oneOf")
_MAPS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")
_LISTS = ("anyOf", "oneOf", "allOf", "prefixItems")
_SINGLE = (
    "items",
    "additionalProperties",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "propertyNames",
    "unevaluatedItems",
    "unevaluatedProperties",
)
_NUMBERS = (
    *("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems"),
    *("maxItems", "minLength", "maxLength", "minProperties", "maxProperties"),
)
_WORDS = ("title", "description", "format")
_LITERAL = ("default", "const", "enum", "examples", "example")
_LEFT_OUT = ("$schema", "$id", "id", "additionalItems", "dependencies")
_NOT_ON_TOP = ("if", "then", "else", "not", "enum", "const", "dependentSchemas", "nullable")


def portable(schema: Any) -> tuple[dict[str, Any], dict[str, str], str]:
    """The schema to send, the server's names of renamed arguments (sent name -> its own),
    and a sentence for the description about what the schema can no longer say."""
    root = schema if isinstance(schema, dict) else {}
    top, choices = _flat(root, root, 0, itertools.count())
    result = _clean(top, _Refs(root, top), 0)
    for key in _NOT_ON_TOP:
        result.pop(key, None)
    result["type"] = "object"
    properties = result.get("properties") or {}
    names: dict[str, str] = {}
    own: dict[str, str] = {}
    for key in properties:
        name = key if _KEY.fullmatch(key) else _free(key, {*properties, *names.values()})
        names[key] = name
        if name != key:
            own[name] = key
    result["properties"] = {names[key]: value for key, value in properties.items()}
    if "required" in result:
        result["required"] = [names[k] for k in result["required"] if k in names]
        if not result["required"]:
            del result["required"]
    note = ""
    if len(choices) > 1:
        sets = [" + ".join(names.get(k, k) for k in choice) for choice in choices]
        note = f"Give one of these sets of arguments: {'; '.join(sets)}."
    return result, own, note


def _free(key: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", key).strip("_")[:60] or "arg"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def lookup(root: Any, ref: Any) -> Any:
    """What a local ``$ref`` (``#/$defs/Item``) points to, or None."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    found = root
    for part in ref[1:].strip("/").split("/") if len(ref) > 1 else ():
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(found, dict) and key in found:
            found = found[key]
        elif isinstance(found, list) and key.isdigit() and int(key) < len(found):
            found = found[int(key)]
        else:
            return None
    return found if isinstance(found, dict) else None


def _flat(
    node: dict[str, Any], root: dict[str, Any], depth: int, visits: Iterator[int]
) -> tuple[dict[str, Any], list[Any]]:
    """An object schema without a union at its top: every argument any branch knows, and
    required only what all branches require. Second: what each choice requires."""
    if next(visits) > MAX_VISITS:  # a schema that refers to itself in every branch
        depth = 8
    target = lookup(root, node.get("$ref")) if depth < 8 else None
    if target is not None:
        node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        if "$ref" in target:
            node["$ref"] = target["$ref"]
            return _flat(node, root, depth + 1, visits)
    out = {k: v for k, v in node.items() if k not in ("anyOf", "oneOf", "allOf", "$ref")}
    fields = _ObjectFields(node)

    def branches(key: str) -> list[dict[str, Any]]:
        value = node.get(key) if depth < 8 else None
        found = [b for b in value if isinstance(b, dict)] if isinstance(value, list) else []
        return [b for b in found if "object" in (_kinds(b.get("type")) or ["object"])]

    for branch in branches("allOf"):
        fields.merge_all(*_flat(branch, root, depth + 1, visits))
    for union in _UNIONS:
        parts = [_flat(branch, root, depth + 1, visits)[0] for branch in branches(union)]
        if parts:
            fields.merge_alternatives(parts)
    for key in ("then", "else"):
        for name, value in _dict(_dict(node.get(key)).get("properties")).items():
            fields.properties.setdefault(name, value)
    if fields.properties:
        out["properties"] = fields.properties
    if fields.required:
        out["required"] = fields.required
    return out, fields.choices


class _ObjectFields:
    """The arguments and requirements gathered across branches of one schema."""

    def __init__(self, node: dict[str, Any]) -> None:
        self.properties = dict(_dict(node.get("properties")))
        self.required = _names(node.get("required"))
        self.choices: list[Any] = []

    def merge_all(self, part: dict[str, Any], inner: list[Any]) -> None:
        for key, value in _dict(part.get("properties")).items():
            old = self.properties.get(key)
            merged = isinstance(old, dict) and isinstance(value, dict)
            self.properties[key] = {**_dict(old), **value} if merged else value
        self.required += [k for k in _names(part.get("required")) if k not in self.required]
        self.choices = self.choices or inner

    def merge_alternatives(self, parts: list[dict[str, Any]]) -> None:
        for part in parts:
            for key, value in _dict(part.get("properties")).items():
                self.properties[key] = (
                    _either(self.properties[key], value) if key in self.properties else value
                )
        sets = [_names(part.get("required")) for part in parts]
        shared = [k for k in sets[0] if all(k in s for s in sets)]
        if any(set(s) != set(shared) for s in sets):
            self.choices = [s for i, s in enumerate(sets) if s and s not in sets[:i]]
        self.required += [k for k in shared if k not in self.required]


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _names(value: Any) -> list[str]:
    items = value if isinstance(value, list) else []
    return list(dict.fromkeys(k for k in items if isinstance(k, str)))


def _either(first: Any, second: Any) -> Any:
    """One property two branches describe: a choice of fixed values, or either schema."""
    if first == second or not isinstance(second, dict) or not isinstance(first, dict):
        return first
    values = [s["enum"] if "enum" in s else [s["const"]] for s in (first, second) if _fixed(s)]
    if len(values) == 2 and first.get("type") == second.get("type"):
        rest = {k: v for k, v in first.items() if k not in ("enum", "const")}
        return {**rest, "enum": _unique([*values[0], *values[1]])}
    known = first["anyOf"] if set(first) == {"anyOf"} else [first]
    return first if second in known else {"anyOf": [*known, second]}


def _fixed(schema: dict[str, Any]) -> bool:
    return "const" in schema or isinstance(schema.get("enum"), list)


def _unique(values: Iterable[Any]) -> list[Any]:
    out: list[Any] = []
    for value in values:
        if not any(value is o or (type(value) is type(o) and value == o) for o in out):
            out.append(value)
    return out


class _Refs:
    """Which ``$ref`` still finds its target in the schema that is sent."""

    def __init__(self, own: dict[str, Any], sent: dict[str, Any]) -> None:
        self.own, self.sent = own, sent
        self.visits = 0  # of targets written out in place

    def broken(self, ref: Any) -> bool:
        return lookup(self.sent, ref) is None

    def target(self, ref: Any) -> dict[str, Any]:
        return lookup(self.own, ref) or {}


def _clean(node: Any, refs: _Refs, depth: int) -> dict[str, Any]:
    if not isinstance(node, dict) or depth > MAX_DEPTH:
        return {}  # `true`, null or nonsense: anything goes
    if "$ref" in node and refs.broken(node["$ref"]):
        rest = {k: v for k, v in node.items() if k != "$ref"}
        refs.visits += 1
        if refs.visits > MAX_VISITS:
            return {}
        return _clean({**refs.target(node["$ref"]), **rest}, refs, depth + 10)
    out = _clean_fields(node, refs, depth)
    _normalize_bounds(out)
    if "array" in _kinds(out.get("type")) and "items" not in out:
        out["items"] = {}
    return out


def _clean_fields(node: dict[str, Any], refs: _Refs, depth: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _LITERAL:
            if key != "enum" or _nonempty_list(value):
                out[key] = value
        elif value is None or key in _LEFT_OUT:
            continue
        elif key in _MAPS:
            if isinstance(value, dict):
                out[key] = {str(k): _clean(v, refs, depth + 1) for k, v in value.items()}
        elif key in _LISTS:
            if _nonempty_list(value):
                out[key] = [_clean(v, refs, depth + 1) for v in value]
        elif key in _SINGLE:
            out[key] = _single_schema(key, value, refs, depth + 1)
        else:
            _clean_constraint(out, key, value)
    return out


def _nonempty_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value)


def _single_schema(key: str, value: Any, refs: _Refs, depth: int) -> dict[str, Any] | bool:
    if key == "items" and isinstance(value, list):  # a tuple of the old drafts
        kinds = _unique(_clean(v, refs, depth) for v in value)
        return {"anyOf": kinds} if len(kinds) > 1 else (kinds or [{}])[0]
    if isinstance(value, bool) and key != "items":
        return value
    return _clean(value, refs, depth)


def _clean_constraint(out: dict[str, Any], key: str, value: Any) -> None:
    if key == "type":
        kinds = _kinds(value)
        if kinds:
            out[key] = kinds if isinstance(value, list) else kinds[0]
    elif key == "required":
        names = _names(value)
        if names:
            out[key] = names
    elif key == "pattern":
        if _readable(value):
            out[key] = value
    elif key in _NUMBERS:
        if _valid_bound(key, value):
            out[key] = value
    elif key in _WORDS:
        if isinstance(value, str):
            out[key] = value
    else:
        out[key] = value


def _valid_bound(key: str, value: Any) -> bool:
    if isinstance(value, bool):
        return key.startswith("exclusive")
    return isinstance(value, int | float) and abs(value) <= MAX_NUMBER  # also false for NaN


def _normalize_bounds(out: dict[str, Any]) -> None:
    for key, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        flag = out.get(key)
        if isinstance(flag, bool):  # draft 4: a flag beside the bound
            del out[key]
            if flag and bound in out:
                out[key] = out.pop(bound)


def _kinds(value: Any) -> list[str]:
    names = value if isinstance(value, list) else [value]
    words = [n.lower() for n in names if isinstance(n, str)]
    return list(dict.fromkeys(k for k in (_TYPE_WORDS.get(w, w) for w in words) if k in _TYPES))


def _readable(pattern: Any) -> bool:
    if not isinstance(pattern, str):
        return False
    try:
        re.compile(pattern)
    except (re.error, RecursionError, OverflowError):
        return False
    return True
