"""Many tools of MCP servers behind two: ``mcp_tools`` shows them, ``mcp_call`` runs one.

Every request carries the definitions of all tools. A few connected servers bring tens of
thousands of tokens that are paid for in each step, although most steps use none of them.
Above ``INLINE_CHARS`` (or ``INLINE_TOOLS``) the model gets their names only and asks for a
definition when it wants to use a tool. The tool list never changes during a session, so
the provider's prompt cache stays valid. A call through ``mcp_call`` is treated as a call
of the tool itself: hooks, the loop guard and the display see its real name and arguments.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import replace
from difflib import get_close_matches
from typing import Any

from karox6.core.messages import ToolCall
from karox6.tools.base import Tool, ToolContext, ToolResult

INLINE_CHARS = 16_000  # definitions up to about 4,000 tokens are sent as they are
INLINE_TOOLS = 80  # OpenAI refuses a request with more than 128, KaroX's own included
CATALOG_CHARS = 8_000  # of tool names in the description of mcp_call
MAX_SHOWN = 8
_WORD = re.compile(r"[a-z0-9]+")


def shelve(tools: Sequence[Tool]) -> list[Tool]:
    """The two tools that stand for ``tools``, or none when those are small enough."""
    if sum(len(definition(t)) for t in tools) <= INLINE_CHARS and len(tools) <= INLINE_TOOLS:
        return []
    return [McpToolsTool(tools), McpCallTool(tools)]


def definition(tool: Tool) -> str:
    schema = json.dumps(tool.parameters, ensure_ascii=False, separators=(",", ":"))
    return f"{tool.name}\n{tool.description}\narguments: {schema}"


def unwrap(call: ToolCall) -> ToolCall:
    """The call that ``mcp_call`` stands for; anything else unchanged."""
    if call.name != "mcp_call":
        return call
    try:
        given = json.loads(call.arguments or "{}")
        name, arguments = given["tool"], given.get("arguments") or {}
    except (ValueError, KeyError, TypeError, AttributeError):
        return call
    if not isinstance(name, str):
        return call
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return replace(call, name=name, arguments=raw)


def _catalog(tools: Sequence[Tool]) -> str:
    """Tool names by server. A server that does not fit is listed with its number of tools."""
    servers: dict[str, list[str]] = {}
    for tool in tools:
        server, _, name = tool.name.removeprefix("mcp__").partition("__")
        servers.setdefault(server, []).append(name)
    lines, room = [], CATALOG_CHARS
    for server, names in sorted(servers.items(), key=lambda item: len(item[1])):
        line = f"mcp__{server}__: {', '.join(names)}"
        if len(line) > room:
            line = f"mcp__{server}__: {len(names)} tools, find them with mcp_tools"
        room -= len(line)
        lines.append(line)
    return "\n".join(lines)


class McpToolsTool:
    name = "mcp_tools"
    read_only = True

    def __init__(self, tools: Sequence[Tool]) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self.description = (
            "Show what tools of the connected MCP servers do and which arguments they take. "
            "Give the full names of tools (see mcp_call), several at once if you need them, or "
            "words to search for."
        )
        self.parameters: dict[str, Any] = {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Full tool names separated by commas, or a few English words.",
                }
            },
            "required": ["query"],
        }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args["query"])
        found = [self._tools[n] for n in re.split(r"[,\s]+", query) if n in self._tools]
        more = 0
        if not found:
            found = self._search(query)
            more = max(len(found) - MAX_SHOWN, 0)
        if not found:
            return ToolResult("No tool matches. The names are in the description of mcp_call.")
        text = "\n\n".join(definition(tool) for tool in found[: None if not more else MAX_SHOWN])
        if more:
            names = ", ".join(tool.name for tool in found[MAX_SHOWN : MAX_SHOWN + 40])
            text += f"\n\n{more} more match: {names}"
        return ToolResult(text)

    def _search(self, query: str) -> list[Tool]:
        words = set(_WORD.findall(query.lower()))
        ranked = []
        for tool in self._tools.values():
            name, about = tool.name.lower(), tool.description.lower()
            score = sum(3 * (w in name) + (w in about) for w in words)
            if score:
                ranked.append((-score, tool.name, tool))
        return [tool for _, _, tool in sorted(ranked, key=lambda row: row[:2])]


class McpCallTool:
    name = "mcp_call"
    read_only = False

    def __init__(self, tools: Sequence[Tool]) -> None:
        self._names = [tool.name for tool in tools]
        self.description = (
            "Run a tool of a connected MCP server. Look up its arguments with mcp_tools first, "
            "unless you have seen them in this conversation. The tools, by server; the full "
            f"name is the prefix and the name together:\n{_catalog(tools)}"
        )
        self.parameters: dict[str, Any] = {
            "type": "object",
            "properties": {
                "tool": {"type": "string", "description": "Full name, mcp__SERVER__TOOL."},
                "arguments": {"type": "object", "description": "The arguments of that tool."},
            },
            "required": ["tool"],
        }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Only for a call that names no known tool: the session runs the others itself."""
        return ToolResult(unknown_tool(str(args.get("tool")), self._names), is_error=True)


def unknown_tool(name: str, names: Sequence[str]) -> str:
    close = [n for n in names if n.endswith(f"__{name}")] or get_close_matches(name, names, 3, 0.5)
    hint = f" Did you mean {' or '.join(close)}?" if close else " Search with mcp_tools."
    return f"Error: no MCP tool is called {name!r}.{hint}"
