"""Argument schemas of MCP servers in a form every API takes. The rules below are refusals
the APIs were seen to give; each one fails the whole request, whatever tool is used."""

import asyncio
import random
import re
import time

import pytest
from tests.scripted import ScriptedProvider, Turn

from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.mcp.remote_tool import McpServerHandle, McpTool
from karox6.mcp.schema import portable
from karox6.mcp.shelf import shelve
from karox6.providers.base import ProviderError
from karox6.providers.gemini import _SCHEMA_KEYS, _schema
from karox6.tools.base import ToolArgsError, ToolResult, parse_arguments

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
        if "$ref" in node:
            target = schema
            for part in node["$ref"][2:].split("/") if node["$ref"] != "#" else ():
                if part not in target:
                    return "dangling $ref"
                target = target[part]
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


NUMBER = {"type": "integer", "exclusiveMinimum": 0}
REAL = {
    "no arguments": ({"type": "object"}, []),
    "nothing at all": (None, []),
    "pydantic union": (
        {
            "anyOf": [{"$ref": "#/$defs/ById"}, {"$ref": "#/$defs/ByName"}],
            "$defs": {
                "ById": {"type": "object", "properties": {"id": NUMBER}, "required": ["id"]},
                "ByName": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                },
            },
        },
        ["id", "name"],
    ),
    "zod-to-json-schema with a name": (
        {
            "$ref": "#/definitions/Args",
            "$schema": "http://json-schema.org/draft-07/schema#",
            "definitions": {
                "Args": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                    "additionalProperties": False,
                }
            },
        },
        ["q"],
    ),
    "one of two is needed": (
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "url": {"type": "string"}},
            "anyOf": [{"required": ["path"]}, {"required": ["url"]}],
        },
        ["path", "url"],
    ),
    "conditions": (
        {
            "type": "object",
            "properties": {"kind": {"enum": ["a", "b"]}},
            "allOf": [
                {
                    "if": {"properties": {"kind": {"const": "a"}}},
                    "then": {"properties": {"size": NUMBER}, "required": ["size"]},
                }
            ],
        },
        ["kind", "size"],
    ),
    "OData names": (
        {
            "type": "object",
            "properties": {"$top": NUMBER, "user name": {"type": "string"}},
            "required": ["$top"],
        },
        ["top", "user_name"],
    ),
    "draft 4": (
        {
            "type": "object",
            "properties": {
                "n": {"type": "number", "minimum": 0, "exclusiveMinimum": True},
                "pair": {"type": "array", "items": [{"type": "string"}, NUMBER]},
                "tags": {"type": "array"},
                "any": True,
                "x": {"type": "any"},
            },
        },
        ["n", "pair", "tags", "any", "x"],
    ),
}


@pytest.mark.parametrize("name", REAL)
def test_schemas_of_real_servers(name):
    given, expected = REAL[name]
    sent, _, _ = portable(given)
    assert refused(sent) is None
    assert list(sent["properties"]) == expected
    assert gemini_refuses(_schema(sent)) is None


def test_an_ordinary_schema_stays_as_it_is():
    plain = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "A file.", "pattern": "^/"},
            "id": {"type": "string", "format": "uuid"},
            "mode": {"type": ["string", "null"], "enum": ["r", "w", None], "default": None},
            "list": {"type": "array", "items": {"$ref": "#/$defs/Item"}, "maxItems": 5},
        },
        "required": ["path"],
        "additionalProperties": False,
        "$defs": {"Item": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Item"}}}},
    }
    assert portable(plain) == (plain, {}, "")


def test_only_what_every_choice_needs_is_required_and_the_choice_is_told():
    def way(kind, *more):
        fields = {"kind": {"type": "string", "const": kind}, **{m: NUMBER for m in more}}
        return {"type": "object", "properties": fields, "required": ["kind", *more]}

    sent, _, note = portable({"oneOf": [way("near", "x"), way("far", "x", "y"), {"type": "null"}]})
    assert sent["required"] == ["kind", "x"]
    assert sent["properties"]["kind"] == {"type": "string", "enum": ["near", "far"]}
    assert note == "Give one of these sets of arguments: kind + x; kind + x + y."


def test_a_renamed_argument_reaches_the_server_under_its_own_name():
    asked = []

    class Connection:
        async def request(self, method, params, timeout):
            asked.append(params)
            return {"content": [{"type": "text", "text": "ok"}]}

    class Context:
        spill_dir = None

    spec = {"name": "list", "description": "Lists.", "inputSchema": REAL["OData names"][0]}
    tool = McpTool(McpServerHandle("crm", Connection(), []), spec)
    asyncio.run(tool.run({"top": 3, "user_name": "a", "other": 1}, Context()))
    assert asked == [{"name": "list", "arguments": {"$top": 3, "user name": "a", "other": 1}}]


def test_null_reaches_a_tool_that_takes_it():
    schema = {
        "properties": {
            "assignee": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "due": {"type": ["string", "null"]},
            "title": {"type": "string"},
        },
        "required": ["due"],
    }
    given = '{"assignee": null, "due": null, "title": null}'
    assert parse_arguments(given, schema) == {"assignee": None, "due": None}
    with pytest.raises(ToolArgsError):
        parse_arguments('{"title": null}', {**schema, "required": ["title"]})


def test_more_tools_than_openai_takes_go_behind_two():
    class Small:
        description, parameters, read_only = "", {}, True

        def __init__(self, n):
            self.name = f"mcp__s__{n}"

    assert shelve([Small(n) for n in range(80)]) == []
    assert len(shelve([Small(n) for n in range(130)])) == 2


def test_gemini_gets_its_own_words():
    sent = _schema(
        {
            "type": "object",
            "properties": {
                "size": {"type": "integer", "exclusiveMinimum": 0},
                "level": {"type": "integer", "enum": [1, 2]},
                "kind": {"const": "a"},
                "when": {"type": ["string", "null"], "format": "date-time"},
                "to": {"type": ["string", "array"], "items": {"type": "string"}},
                "who": {"oneOf": [{"type": "string", "format": "email"}, {"type": "null"}]},
                "tree": {"$ref": "#/$defs/Node"},
                "additionalProperties": {"type": "boolean"},
            },
            "$defs": {"Node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}},
            "additionalProperties": False,
        }
    )
    assert gemini_refuses(sent) is None
    fields = sent["properties"]
    assert fields["size"] == {"type": "integer", "minimum": 1}
    assert fields["level"] == {"type": "integer", "description": "One of: 1, 2"}
    assert fields["kind"] == {"type": "string", "enum": ["a"]}
    assert fields["when"] == {"type": "string", "nullable": True, "format": "date-time"}
    assert fields["to"]["anyOf"] == [
        {"type": "string"},
        {"type": "array", "items": {"type": "string"}},
    ]
    assert fields["who"] == {"type": "string", "nullable": True}
    assert fields["tree"]["properties"]["next"]["type"] == "object"
    assert fields["additionalProperties"] == {"type": "boolean"}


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


class Strict(ScriptedProvider):
    """Refuses the schema of some tools, in the words of ``say(number, name)``."""

    def __init__(self, turns, say):
        super().__init__(turns)
        self.say, self.sent = say, []

    async def complete(self, request, on_delta=None):
        self.sent.append(request.tools)
        for number, tool in enumerate(request.tools):
            if "odd" in tool.parameters["properties"]:
                raise ProviderError("bad_request", self.say(number, tool.name), status=400)
        return await super().complete(request, on_delta)


SAID = {
    "openai": (lambda n, name: f"Invalid schema for function '{name}': what is odd?", 3),
    "anthropic": (lambda n, name: f"tools.{n}.custom.input_schema.properties: odd", 3),
    "gemini": (lambda n, name: "Request contains an invalid argument.", 2),
    "something else": (lambda n, name: "max_tokens is too large", 0),
}


@pytest.mark.parametrize("words", SAID)
def test_a_schema_refused_for_a_reason_we_do_not_know(tmp_path, words):
    say, requests = SAID[words]

    class Tool:
        read_only, description = True, "d"

        def __init__(self, name, *arguments):
            self.name = name
            fields = {a: {"type": "integer"} for a in arguments}
            self.parameters = {"type": "object", "properties": fields, "required": list(fields)}

        async def run(self, args, ctx):
            return ToolResult(f"got {args}")

    tools = [Tool("mcp__s__a", "x"), Tool("mcp__s__b", "odd"), Tool("mcp__s__c", "odd")]
    turns = [Turn(calls=[("mcp__s__b", {"odd": "3"})]), Turn(text="done")]
    provider = Strict(turns, say)
    config = SessionConfig(model="t", workspace=tmp_path, home=tmp_path / "home")
    session = Session(config, provider, extra_tools=tools)

    async def go():
        return [e async for e in session.run("go")]

    events = asyncio.run(go())
    if not requests:
        assert events[-1].status == "error"
        return
    assert events[-1].status == "completed"
    assert len(provider.sent) == requests + 1  # refusals and their repairs, then one step more
    sent = {t.name: t for t in provider.sent[-1]}
    assert sent["mcp__s__b"].parameters == {"type": "object", "properties": {}}
    assert '"odd":{"type":"integer"}' in sent["mcp__s__b"].description
    assert [m.content for m in session.messages if m.role == "tool"] == ["got {'odd': 3}"]
    if words == "openai":  # named ones only, at first
        first = {t.name: t for t in provider.sent[1]}
        assert first["mcp__s__c"].parameters["required"] == ["odd"]


def test_a_schema_that_refers_to_itself_everywhere_is_cut_short():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "anyOf": [{"$ref": "#"}] * 10,
    }
    started = time.monotonic()
    sent, _, _ = portable(schema)
    assert time.monotonic() - started < 5
    assert sent["properties"] == {"a": {"type": "string"}}


def test_a_union_branch_that_refers_to_itself_is_cut_short():
    again = {f"p{i}": {"$ref": "#/anyOf/0"} for i in range(40)}
    started = time.monotonic()
    portable({"type": "object", "anyOf": [{"type": "object", "properties": again}] * 2})
    assert time.monotonic() - started < 5
