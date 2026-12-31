"""Servers and settings of the MCP client tests."""

from __future__ import annotations

import json
from pathlib import Path

FAKE = str(Path(__file__).with_name("fake_mcp_server.py"))


def write_config(tmp_path, servers):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    return path
