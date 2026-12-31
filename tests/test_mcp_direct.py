"""Tools of KaroX given directly to an MCP client."""

from __future__ import annotations

import asyncio
import base64

import pytest
from tests.mcp_direct_kit import call, make_server, rpc

from karox6.cli import main
from karox6.mcp.tool_specs import TOOLS
from karox6.tools import screen
from karox6.tools import shot as shots
from karox6.tools.png import ScreenError, encode_png
from karox6.tools.registry import build_tools
from karox6.tools.shell import detect_shell


def test_tools_list_and_instructions(tmp_path):
    server, direct = make_server(tmp_path)
    shell = direct.shell_name

    async def go():
        init = await rpc(server, "initialize", {"protocolVersion": "2025-06-18"})
        assert "direct access" in init["result"]["instructions"]
        tools = {t["name"]: t for t in (await rpc(server, "tools/list"))["result"]["tools"]}
        assert set(tools) == {
            "read",
            "write",
            "edit",
            "grep",
            "glob",
            shell,
            "job_output",
            "job_list",
            "job_kill",
            "screenshot",
        }
        for name in ("read", "grep", "glob", "job_output", "job_list", "screenshot"):
            assert tools[name]["annotations"]["readOnlyHint"] is True, name
            assert tools[name]["annotations"]["destructiveHint"] is False, name
        for name in ("write", "edit", shell, "job_kill"):
            assert tools[name]["annotations"]["destructiveHint"] is True, name
            assert tools[name]["annotations"]["readOnlyHint"] is False, name
        assert tools[shell]["inputSchema"]["properties"]["confirmed"]["type"] == "boolean"
        assert "confirmed" not in direct.tools[shell].parameters["properties"]  # agent's own
        assert "50000" in tools[shell]["inputSchema"]["properties"]["timeout"]["description"]
        assert tools["screenshot"]["annotations"]["openWorldHint"] is False
        assert "Call screenshot to see" in init["result"]["instructions"]
        refused = await rpc(server, "tools/call", {"name": "karox_run", "arguments": {}})
        assert refused["error"]["code"] == -32602
        await direct.shutdown()

    asyncio.run(go())


def test_confirmed_is_offered_only_when_asking(tmp_path):
    _, direct = make_server(tmp_path, approval_mode="deny")
    shell = next(t for t in direct.specs() if t["name"] == direct.shell_name)
    assert "confirmed" not in shell["inputSchema"]["properties"]
    assert "leave such steps to the user" in direct.instructions


def test_read_write_edit_round_trip(tmp_path):
    server, direct = make_server(tmp_path)
    root = direct.root

    async def go():
        text, error = await call(server, "write", file_path="pkg/a.txt", content="one\ntwo\n")
        assert (error, text) == (False, "Created pkg/a.txt (2 lines).")
        text, error = await call(server, "read", file_path="pkg/a.txt")
        assert not error
        assert "1: one\n2: two" in text
        text, error = await call(
            server, "edit", file_path="pkg/a.txt", old_string="two", new_string="2"
        )
        assert (error, text) == (
            False,
            "Edited pkg/a.txt: replaced 1 occurrence.\nThe edited region now reads:\n1: one\n2: 2",
        )
        assert (root / "pkg" / "a.txt").read_text() == "one\n2\n"
        (root / "b.txt").write_text("old\n")
        text, error = await call(server, "write", file_path="b.txt", content="new\n")
        assert error
        assert "has not been read" in text
        text, error = await call(server, "grep", pattern="^one$")
        assert not error
        assert "pkg/a.txt" in text
        text, error = await call(server, "glob", pattern="*.txt")
        assert not error
        assert "b.txt" in text
        text, error = await call(server, "edit", file_path="pkg/a.txt")
        assert error
        assert "missing required 'old_string'" in text
        await direct.shutdown()

    asyncio.run(go())


def test_shell_and_background_job(tmp_path):
    server, direct = make_server(tmp_path)
    shell = direct.shell_name

    async def go():
        text, error = await call(server, shell, command="echo hello-direct")
        assert not error
        assert "hello-direct" in text
        assert text.endswith("[exit code: 0]")
        started, error = await call(server, shell, command="echo bg-out", run_in_background=True)
        assert not error
        assert "background job 1" in started
        text, error = await call(server, "job_output", job_id="1", wait=True, timeout=20000)
        assert not error
        assert "bg-out" in text
        assert "exited with code 0" in text
        listed, _ = await call(server, "job_list")
        assert listed.startswith("1: exited with code 0")
        await direct.shutdown()

    asyncio.run(go())


def test_concurrent_commands_keep_their_own_output(tmp_path):
    """Clients may send calls in parallel: each command needs its own log and script."""
    server, direct = make_server(tmp_path)

    async def go():
        commands = [f"echo out-{i}" for i in range(4)]
        results = await asyncio.gather(
            *(call(server, direct.shell_name, command=c) for c in commands)
        )
        for i, (text, error) in enumerate(results):
            assert not error
            assert text.startswith(f"out-{i}\n")
        await direct.shutdown()

    asyncio.run(go())


def test_a_long_command_returns_before_the_client_gives_up(tmp_path, monkeypatch):
    monkeypatch.setattr("karox6.mcp.direct.CALL_WAIT_MS", 1000)
    server, direct = make_server(tmp_path)

    async def go():
        text, error = await call(server, direct.shell_name, command="sleep 20", timeout=600000)
        assert not error
        assert "still running after 1000 ms; moved to background job 1" in text
        text, error = await call(server, "job_kill", job_id="1")
        assert (error, text) == (False, "Job 1 stopped.")
        await direct.shutdown()

    asyncio.run(go())


@pytest.mark.parametrize("timeout", ["5000", -1, 10**9])
def test_shell_timeout_from_the_client_is_coerced(tmp_path, timeout):
    server, direct = make_server(tmp_path)

    async def go():
        text, error = await call(server, direct.shell_name, command="echo ok", timeout=timeout)
        assert not error, text
        assert "ok" in text
        await direct.shutdown()

    asyncio.run(go())


def test_direct_mode_needs_no_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))  # no user config with a default model
    monkeypatch.delenv("KAROX_MODEL", raising=False)
    monkeypatch.delenv("KAROX_CONFIG", raising=False)
    with pytest.raises(SystemExit):
        main(["mcp", "--tunnel", "tailscale", "--no-mcp"])
    assert "--model is required" in capsys.readouterr().err
    # Past the model check: the next check (tunnel without --http) answers instead.
    assert main(["mcp", "--direct", "--tunnel", "tailscale", "--no-mcp"]) == 2
    assert "--tunnel needs --http" in capsys.readouterr().err


def test_screenshot_can_be_left_out_and_is_not_an_agent_tool(tmp_path):
    _, direct = make_server(tmp_path, screenshot=False)
    assert "screenshot" not in {t["name"] for t in direct.specs()}
    assert "Call screenshot" not in direct.instructions  # the root path may say screenshot
    assert "screenshot" not in {t["name"] for t in TOOLS}
    assert "screenshot" not in {t.name for t in build_tools(detect_shell())}


def test_no_screenshot_flag_reaches_direct_mode(tmp_path, monkeypatch):
    seen = {}

    class Stop(ValueError):
        pass

    def fake_direct(root, **kwargs):
        seen.update(kwargs)
        raise Stop("stop here")

    monkeypatch.setattr("karox6.mcp.direct.DirectTools", fake_direct)
    # A key variable of its own: direct mode removes it from this process's environment.
    common = ["mcp", "--direct", "--no-mcp", "--api-key-env", "KAROX_SCREEN_TEST_KEY"]
    common += ["--home", str(tmp_path), "--root", str(tmp_path)]
    assert main([*common, "--no-screenshot"]) == 2
    assert seen["screenshot"] is False
    assert main(common) == 2
    assert seen["screenshot"] is True


def test_screenshot_reply_carries_the_image(tmp_path, monkeypatch):
    server, direct = make_server(tmp_path)
    png = encode_png(2, 1, bytes([255, 0, 0, 0, 0, 255]))
    asked = []

    def fake_capture(window, max_width):
        asked.append((window, max_width))
        if window == "missing":
            raise ScreenError("no visible window title contains 'missing'")
        return shots.Shot(png, 2, 1, "the whole desktop (1 monitor, 2x1 px)")

    monkeypatch.setattr(screen, "capture", fake_capture)

    async def go():
        params = {"name": "screenshot", "arguments": {"max_width": 99999}}
        result = (await rpc(server, "tools/call", params))["result"]
        image, text = result["content"]
        assert image == {
            "type": "image",
            "data": base64.b64encode(png).decode("ascii"),
            "mimeType": "image/png",
        }
        assert text["type"] == "text"
        assert text["text"].startswith("Captured the whole desktop (1 monitor, 2x1 px)")
        assert result["isError"] is False
        text, error = await call(server, "screenshot", window="missing")
        assert error
        assert text == "Error: no visible window title contains 'missing'"
        assert asked == [(None, shots.MAX_WIDTH), ("missing", shots.DEFAULT_WIDTH)]
        await direct.shutdown()

    asyncio.run(go())
