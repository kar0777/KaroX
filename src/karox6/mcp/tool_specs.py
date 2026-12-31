"""The tools KaroX offers MCP clients."""

from __future__ import annotations

from typing import Any

_RUN_ID = {"type": "string", "description": "run id returned by karox_run"}
_DETAIL = {
    "type": "string",
    "enum": ["brief", "full"],
    "description": "brief (default): 'log', one line per action; full: raw 'events'",
}
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
TOOLS: list[dict[str, Any]] = [
    {
        "name": "karox_run",
        "title": "Start a KaroX task",
        "description": (
            "Start the coding agent on a task in a project directory. Returns run_id at once, "
            "or after wait_seconds with the first progress (the agent keeps working in the "
            "background); then poll karox_status. Pass session_id to continue an earlier "
            "conversation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "what the agent should do"},
                "cwd": {
                    "type": "string",
                    "description": "project directory (absolute, or relative to the server "
                    "root); default: the server root",
                },
                "session_id": {"type": "string", "description": "continue this session"},
                "request_id": {
                    "type": "string",
                    "description": "idempotency key: a repeated call with the same key returns "
                    "the existing run instead of starting a new one",
                },
                "wait_seconds": {
                    "type": "number",
                    "description": "wait up to this long (max 50) for the first events",
                },
                "detail": _DETAIL,
            },
            "required": ["task"],
        },
        "annotations": {"destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "karox_status",
        "title": "Run status and events",
        "description": (
            "State of a run: status (running | completed | error | limit | loop | "
            "cancelled), what happened since index 'since' (log: one line per action), "
            "pending approvals, final_text when done. wait_seconds (max 50) long-polls until "
            "something new happens."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": _RUN_ID,
                "since": {"type": "integer", "description": "first event index to return"},
                "wait_seconds": {"type": "number", "description": "long-poll time, max 50"},
                "detail": _DETAIL,
            },
            "required": ["run_id"],
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "karox_approve",
        "title": "Answer an approval",
        "description": (
            "Allow or deny a destructive command the agent is waiting on (see "
            "pending_approvals in karox_status). Ask the user before allowing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": _RUN_ID,
                "approval_id": {"type": "string"},
                "approve": {"type": "boolean"},
            },
            "required": ["run_id", "approval_id", "approve"],
        },
        "annotations": {"destructiveHint": True, "openWorldHint": False},
    },
    {
        "name": "karox_cancel",
        "title": "Cancel a run",
        "description": "Stop a running task.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": _RUN_ID},
            "required": ["run_id"],
        },
        "annotations": {"destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "karox_diff",
        "title": "Diff of the workspace",
        "description": (
            "git diff of the run's project directory against HEAD, plus untracked files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": _RUN_ID,
                "max_chars": {"type": "integer", "description": "cap (default 40000)"},
            },
            "required": ["run_id"],
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "karox_files",
        "title": "Changed files",
        "description": "Files the run's session changed.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": _RUN_ID},
            "required": ["run_id"],
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "karox_runs",
        "title": "List runs",
        "description": "All runs started through this server, oldest first.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": _READ_ONLY,
    },
]
