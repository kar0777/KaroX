"""A tool of an external MCP server, and its result as the model gets it."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from karox6.context.spill import limit_output
from karox6.mcp.connection import CALL_TIMEOUT_S, Connection, McpClientError
from karox6.mcp.http_connection import CONNECT_TIMEOUT_S
from karox6.mcp.launch import initialize, open_connection
from karox6.mcp.schema import portable
from karox6.mcp.stdio_connection import StdioConnection
from karox6.tools.base import ToolContext, ToolResult

INLINE_CHARS = 30_000
MAX_RESTARTS = 3
_NAME_RX = re.compile(r"[^A-Za-z0-9_-]+")
_MEDIA_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "audio/wav": ".wav",
    "audio/mpeg": ".mp3",
}


@dataclass(slots=True)
class McpServerHandle:
    name: str
    connection: Connection
    tools: list[dict[str, Any]]
    spec: dict[str, Any] = field(default_factory=dict)
    call_timeout: float = CALL_TIMEOUT_S
    restarts: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def ensure_running(self) -> None:
        """Restart a stdio server that died since the last call (bounded)."""
        connection = self.connection
        if not isinstance(connection, StdioConnection) or connection.alive or not self.spec:
            return
        async with self.lock:
            if self.connection is not connection:
                return  # another call restarted it meanwhile
            if self.restarts >= MAX_RESTARTS:
                raise connection.gone(f"server exited and was restarted {MAX_RESTARTS} times")
            self.restarts += 1
            await connection.close()
            fresh = await open_connection(self.spec)
            if not isinstance(fresh, StdioConnection):  # the spec of a stdio server
                await fresh.close()
                raise McpClientError("cannot restart: the server is no longer a local command")
            try:
                await initialize(fresh)
            except BaseException as exc:
                await fresh.close()
                self.connection = fresh  # dead as well; its stderr tells the next caller why
                if isinstance(exc, TimeoutError):
                    raise fresh.gone(
                        f"restarted server did not initialize within {CONNECT_TIMEOUT_S:g}s"
                    ) from None
                raise
            self.connection = fresh


class McpTool:
    """A tool of an external MCP server, adapted to the KaroX Tool protocol."""

    def __init__(self, server: McpServerHandle, spec: dict[str, Any]) -> None:
        self.server = server
        self.remote_name = str(spec["name"])
        self.name = tool_name(server.name, self.remote_name)
        text = str(spec.get("description") or spec.get("title") or self.remote_name)
        self.parameters, self._own_names, note = portable(spec.get("inputSchema"))
        about = f"[MCP server {server.name}] {text}"[: 2000 - len(note[:500])]
        self.description = f"{about} {note[:500]}" if note else about
        annotations = spec.get("annotations") or {}
        self.read_only = annotations.get("readOnlyHint") is True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        server = self.server
        given = {self._own_names.get(name, name): value for name, value in args.items()}
        try:
            await server.ensure_running()
            result = await server.connection.request(
                "tools/call", {"name": self.remote_name, "arguments": given}, server.call_timeout
            )
        except TimeoutError:
            return ToolResult(
                f"MCP server {server.name}: {self.remote_name} did not answer within "
                f"{server.call_timeout:g}s; the call was cancelled.",
                is_error=True,
            )
        except (McpClientError, httpx.HTTPError, OSError) as exc:
            return ToolResult(f"MCP server {server.name} failed: {exc}", is_error=True)
        pictures: list[Path] = []
        text = render_result(result, save_dir=ctx.spill_dir, name=self.name, saved=pictures)
        inline, _ = limit_output(
            text, spill_dir=ctx.spill_dir, name=self.name, max_chars=INLINE_CHARS
        )
        return ToolResult(inline, is_error=bool(result.get("isError")), images=pictures)


def tool_name(server: str, tool: str) -> str:
    name = f"mcp__{_NAME_RX.sub('_', server)}__{_NAME_RX.sub('_', tool)}"
    return name[:64]


def render_result(
    result: dict[str, Any],
    *,
    save_dir: Path | None = None,
    name: str = "mcp",
    saved: list[Path] | None = None,
) -> str:
    """The result as text; saved pictures are added to ``saved`` when it is given."""
    parts: list[str] = []
    for block in result.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("image", "audio") and save_dir is not None:
            text, path = _save_media(block, save_dir, name, len(parts) + 1)
            parts.append(text)
            if path is not None and saved is not None and block.get("type") == "image":
                saved.append(path)
        elif kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "resource":
            resource = block.get("resource") or {}
            parts.append(str(resource.get("text") or f"[resource {resource.get('uri', '')}]"))
        elif kind == "resource_link":
            parts.append(f"[resource link {block.get('uri', '')}]")
        else:
            parts.append(f"[{kind} content omitted]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=1))
    return "\n".join(parts) or "(no output)"


def _save_media(
    block: dict[str, Any], save_dir: Path, name: str, number: int
) -> tuple[str, Path | None]:
    """An image or audio block: its bytes go to a file the model can name to the user (or
    open with a tool) instead of being dropped."""
    kind = str(block.get("type"))
    mime = str(block.get("mimeType") or "")
    try:
        data = base64.b64decode(str(block.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        return f"[{kind} content omitted: not valid base64]", None
    if not data:
        return f"[{kind} content omitted: empty]", None
    ext = _MEDIA_EXT.get(mime, ".bin")
    stem = _NAME_RX.sub("_", name)[:60]
    path = save_dir / f"{stem}-{time.strftime('%H%M%S')}-{number}-{uuid.uuid4().hex[:8]}{ext}"
    try:
        save_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError as exc:
        return f"[{kind} content omitted: cannot save it ({exc})]", None
    return f"[{kind} {mime or 'of unknown type'}, {len(data)} bytes, saved to {path}]", path
