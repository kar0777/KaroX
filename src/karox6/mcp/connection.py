"""A connection to an MCP server: a child process or Streamable HTTP."""

from __future__ import annotations

from typing import Any, Protocol

PROTOCOL_VERSION = "2025-06-18"
CALL_TIMEOUT_S = 600.0


class McpClientError(Exception):
    pass


class Connection(Protocol):
    async def request(self, method: str, params: dict[str, Any], timeout: float) -> Any: ...

    async def notify(self, method: str, params: dict[str, Any]) -> None: ...

    async def close(self) -> None: ...


def call_timeout(spec: dict[str, Any]) -> float:
    """Per-call limit from the server's ``timeout`` (seconds), else the default."""
    value = spec.get("timeout")
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return float(value)
    return CALL_TIMEOUT_S


def negotiated_version(result: Any) -> str:
    """The revision the server chose in its initialize reply (ours when it names none)."""
    version = result.get("protocolVersion") if isinstance(result, dict) else None
    return version if isinstance(version, str) and version.strip() else PROTOCOL_VERSION


def result_of(reply: Any) -> Any:
    if not isinstance(reply, dict):
        raise McpClientError("malformed JSON-RPC reply")
    if "error" in reply:
        error = reply["error"] or {}
        raise McpClientError(f"{error.get('code')}: {error.get('message')}")
    return reply.get("result") or {}


def answer_to(message: dict[str, Any]) -> dict[str, Any]:
    """What KaroX says to a request of the server."""
    method = str(message.get("method"))
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "ping":
        reply["result"] = {}
    else:
        reply["error"] = {"code": -32601, "message": f"KaroX does not support {method}"}
    return reply
