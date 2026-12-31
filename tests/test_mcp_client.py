"""Servers KaroX starts itself, and what they return."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from tests.mcp_client_kit import FAKE, write_config
from tests.scripted import ScriptedProvider, Turn

from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.mcp import client, launch
from karox6.mcp.client import close_all, load_mcp_tools
from karox6.mcp.remote_tool import render_result, tool_name
from karox6.tools.base import ToolResult


def test_stdio_server_tools_and_calls(tmp_path, ctx):
    config = write_config(
        tmp_path,
        {
            "fake": {"command": sys.executable, "args": [FAKE]},
            "broken": {"command": str(tmp_path / "no-such-binary")},
            "off": {"command": sys.executable, "args": [FAKE], "disabled": True},
        },
    )

    async def go():
        tools, handles = await load_mcp_tools(config)
        try:
            by_name = {t.name: t for t in tools}
            assert set(by_name) == {"mcp__fake__echo", "mcp__fake__add"}  # paged list, 2 pages
            assert by_name["mcp__fake__add"].read_only is True
            assert by_name["mcp__fake__echo"].read_only is False
            echoed = await by_name["mcp__fake__echo"].run({"text": "hi"}, ctx)
            assert echoed.content == "echo: hi"
            summed = await by_name["mcp__fake__add"].run({"a": 2, "b": 3}, ctx)
            assert json.loads(summed.content) == {"sum": 5}
        finally:
            await close_all(handles)

    asyncio.run(go())


def test_session_uses_mcp_tool(tmp_path):
    config = write_config(tmp_path, {"fake": {"command": sys.executable, "args": [FAKE]}})

    async def go():
        tools, handles = await load_mcp_tools(config)
        provider = ScriptedProvider(
            [Turn(calls=[("mcp__fake__echo", {"text": "from model"})]), Turn(text="ok")]
        )
        cfg = SessionConfig(model="t", workspace=tmp_path, home=tmp_path / "home")
        session = Session(cfg, provider, extra_tools=tools)
        try:
            events = [e async for e in session.run("go")]
        finally:
            await close_all(handles)
        assert events[-1].status == "completed"
        names = [s.name for s in provider.requests[0].tools]
        assert "mcp__fake__echo" in names
        assert "bash" in names or "shell" in names or "powershell" in names
        result = next(m for m in session.messages if m.role == "tool")
        assert result.content == "echo: from model"

    asyncio.run(go())


class Remote:
    """A tool of a server with a definition of ordinary size."""

    read_only = True

    def __init__(self, server, name):
        self.name, self.description = f"mcp__{server}__{name}", f"{name} of {server}. " * 20
        self.parameters = {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        }

    async def run(self, args, ctx):
        return ToolResult(f"{self.name} got {args}")


def test_many_mcp_tools_are_shown_by_name_only(tmp_path):
    tools = [
        Remote(s, f"{v}_{n}")
        for s in ("hub", "desk")
        for v in ("get", "list")
        for n in "abcdefghijklmnop"
    ]
    asked = [
        ("mcp_tools", {"query": "mcp__hub__get_a, mcp__desk__list_b"}),
        ("mcp_tools", {"query": "get hub"}),
        ("mcp_call", {"tool": "mcp__hub__get_a", "arguments": {"id": 7}}),
        ("mcp_call", {"tool": "mcp__hub__get_a", "arguments": {}}),
        ("mcp_call", {"tool": "get_a"}),
        ("mcp__desk__list_b", {"id": "3"}),
    ]

    def session(tools, turns):
        cfg = SessionConfig(model="t", workspace=tmp_path, home=tmp_path / "home")
        return Session(cfg, ScriptedProvider(turns), extra_tools=tools)

    async def go():
        chat = session(tools, [Turn(calls=[call]) for call in asked] + [Turn(text="ok")])
        events = [e async for e in chat.run("go")]
        return chat, events

    chat, events = asyncio.run(go())
    sent = {t.name: t for t in chat.provider.requests[0].tools}
    assert "mcp_call" in sent
    assert not any(name.startswith("mcp__") for name in sent)
    assert "mcp__hub__: get_a, get_b" in sent["mcp_call"].description
    first, search, ran, wrong, short, direct = [m for m in chat.messages if m.role == "tool"]
    assert first.content.count("arguments: {") == 2
    assert "40 more match" in search.content
    assert (ran.name, ran.content) == ("mcp_call", "mcp__hub__get_a got {'id': 7}")
    assert "missing required 'id'" in wrong.content
    assert '"properties"' in wrong.content
    assert "Did you mean mcp__hub__get_a or mcp__desk__get_a?" in short.content
    assert direct.content == "mcp__desk__list_b got {'id': 3}"
    # the display and the hooks see the tool itself
    assert [e.name for e in events if e.type == "tool_started"][2] == "mcp__hub__get_a"
    # a few tools stay as they are
    few = session(tools[:3], [])
    assert "mcp__hub__get_a" in {t.name for t in few.tools}


def test_helpers():
    assert tool_name("my server", "do.thing") == "mcp__my_server__do_thing"
    assert len(tool_name("s" * 80, "t")) == 64
    assert render_result({"content": [{"type": "image", "data": "x"}]}) == "[image content omitted]"
    assert render_result({"content": []}) == "(no output)"
    text = render_result({"content": [{"type": "resource", "resource": {"text": "body"}}]})
    assert text == "body"


def test_failed_server_warning_quotes_its_stderr(tmp_path, capsys):
    code = "import sys; sys.stderr.write('boom: config file missing\\n'); sys.exit(3)"
    config = write_config(tmp_path, {"bad": {"command": sys.executable, "args": ["-c", code]}})
    tools, handles = asyncio.run(load_mcp_tools(config))
    assert tools == []
    assert handles == []
    err = capsys.readouterr().err
    assert "'bad' skipped" in err
    assert "boom: config file missing" in err


def test_cancelled_load_closes_the_servers_already_connected(tmp_path, monkeypatch):
    import contextlib

    import pytest

    from karox6.mcp import client

    config = write_config(
        tmp_path,
        {
            "fake": {"command": sys.executable, "args": [FAKE]},
            # Never answers initialize: the load is still waiting on it when cancelled.
            "mute": {"command": sys.executable, "args": ["-c", "import time; time.sleep(60)"]},
        },
    )
    closed: list[str] = []
    real_close = client.close_all

    async def recording_close(handles):
        closed.extend(h.name for h in handles)
        await real_close(handles)

    monkeypatch.setattr(client, "close_all", recording_close)

    async def go():
        task = asyncio.ensure_future(load_mcp_tools(config))
        await asyncio.sleep(3)  # the fake server connects in well under a second
        assert not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert closed == ["fake"]

    bad = tmp_path / "list.json"
    bad.write_text("[]")
    with pytest.raises(ValueError, match="JSON object"):
        asyncio.run(load_mcp_tools(bad))


def test_stdio_command_is_resolved_through_pathext_on_windows(monkeypatch):
    monkeypatch.setattr(launch.sys, "platform", "win32")
    monkeypatch.setattr(
        launch.shutil, "which", lambda name, path=None: "C:/node/npx.CMD" if name == "npx" else None
    )
    assert launch._executable("npx") == "C:/node/npx.CMD"
    assert launch._executable("no-such-tool") == "no-such-tool"
    monkeypatch.setattr(launch.sys, "platform", "linux")
    assert launch._executable("npx") == "npx"


def test_config_variables_and_the_legacy_sse_type(tmp_path, monkeypatch):
    from karox6.mcp.connection import McpClientError
    from karox6.mcp.launch import expand_vars

    monkeypatch.setenv("KX_TEST_TOKEN", "tok123")
    assert expand_vars("Bearer ${KX_TEST_TOKEN}") == "Bearer tok123"
    assert expand_vars("${env:KX_TEST_TOKEN}/x") == "tok123/x"
    assert expand_vars("$HOME and {plain}") == "$HOME and {plain}"
    monkeypatch.delenv("KX_MISSING_VAR", raising=False)
    with pytest.raises(McpClientError, match="KX_MISSING_VAR"):  # never an empty token
        expand_vars("${KX_MISSING_VAR}")

    config = write_config(
        tmp_path,
        {
            "old": {"type": "sse", "url": "http://127.0.0.1:9/sse"},
            "fake": {
                "command": sys.executable,
                "args": [FAKE],
                "env": {"FAKE_TOKEN": "${KX_TEST_TOKEN}"},
            },
        },
    )
    warnings = []

    async def go():
        tools, handles = await load_mcp_tools(config, warn=warnings.append)
        await close_all(handles)
        return tools

    tools = asyncio.run(go())
    assert {t.name for t in tools} == {"mcp__fake__echo", "mcp__fake__add"}
    assert len(warnings) == 1
    assert "legacy HTTP+SSE" in warnings[0]


def test_same_named_tools_get_a_suffix_instead_of_hiding_one(tmp_path):
    config = write_config(
        tmp_path,
        {
            "a.b": {"command": sys.executable, "args": [FAKE]},
            "a_b": {"command": sys.executable, "args": [FAKE]},
        },
    )
    warnings = []

    async def go():
        tools, handles = await load_mcp_tools(config, warn=warnings.append)
        await close_all(handles)
        return sorted(t.name for t in tools)

    names = asyncio.run(go())
    assert names == ["mcp__a_b__add", "mcp__a_b__add_2", "mcp__a_b__echo", "mcp__a_b__echo_2"]
    assert len(warnings) == 2


@pytest.mark.parametrize(
    "spec",
    [
        {"command": "tool", "args": ["-y", "a b", "C:/x"]},
        {"command": "tool", "args": '-y "a b" C:/x'},
        {"command": ["tool", "-y", "a b", "C:/x"]},
    ],
)
def test_the_ways_configs_write_a_command(spec):
    assert launch.expand_words(spec) == ["tool", "-y", "a b", "C:/x"]
    assert client.describe_server(spec) == ("stdio", "tool -y a b C:/x")


def test_a_command_with_an_open_quote_is_reported(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text('{"mcpServers": {"a": {"command": "tool", "args": "-y \\"b"}}}')
    said = []
    assert asyncio.run(client.load_mcp_tools(config, warn=said.append)) == ([], [])
    assert "skipped: No closing quotation" in said[0]
    assert client.describe_server({"command": "tool", "args": '-y "b'}) == ("stdio", 'tool -y "b')
