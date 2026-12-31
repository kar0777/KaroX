"""What the model providers take as a schema."""

from __future__ import annotations

import re

from karox6.providers.gemini import _SCHEMA_KEYS

UNIONS = ("anyOf", "oneOf", "allOf")
TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}


def nested(schema):
    """Every schema inside ``schema``, itself first."""
    yield schema
    for key in ("properties", "$defs", "definitions", "patternProperties"):
        for child in schema.get(key, {}).values():
            yield from nested(child)
    for key in (*UNIONS, "prefixItems"):
        for child in schema.get(key, []):
            yield from nested(child)
    for key in ("items", "additionalProperties", "not"):
        if isinstance(schema.get(key), dict):
            yield from nested(schema[key])


def _found(ref, schema):
    for part in ref[2:].split("/") if ref != "#" else ():
        if part not in schema:
            return False
        schema = schema[part]
    return True


def refused(schema):
    """What OpenAI or Anthropic would refuse in an MCP tool's schema."""
    if schema.get("type") != "object" or not isinstance(schema.get("properties"), dict):
        return "no object with properties"
    if any(k in schema for k in (*UNIONS, "enum", "const", "not", "$ref")):
        return "a union at the top"
    if not all(re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", k) for k in schema["properties"]):
        return "property name"
    for node in nested(schema):
        if not isinstance(node, dict):
            return "not a schema"
        kinds = node.get("type", [])
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not set(kinds) <= TYPES:
            return "type"
        if "array" in kinds and not isinstance(node.get("items"), dict):
            return "array without items"
        if any(isinstance(node.get(k), bool) for k in ("exclusiveMinimum", "exclusiveMaximum")):
            return "draft 4"
        names = node.get("required", [])
        if not isinstance(names, list) or len(set(names)) != len(names):
            return "required"
        if "pattern" in node:
            re.compile(node["pattern"])
        if "$ref" in node and not _found(node["$ref"], schema):
            return "dangling $ref"
    return None


def gemini_refuses(schema):
    known = _SCHEMA_KEYS | {"type", "format", "enum", "items", "properties", "required", "anyOf"}
    for node in nested(schema):
        if set(node) - known:
            return f"unknown name {set(node) - known}"
        if not isinstance(node.get("type", ""), str):
            return "a list of types"
        if not all(isinstance(v, str) and v for v in node.get("enum", [])):
            return "enum of something else than texts"
        if not set(node.get("required", [])) <= set(node.get("properties", {})):
            return "required without a property"
        if node.get("type") == "array" and "items" not in node:
            return "array without items"
    return None
