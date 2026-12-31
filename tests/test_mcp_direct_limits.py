"""What direct mode asks about, refuses and masks."""

from __future__ import annotations

import asyncio
import subprocess

import pytest
from tests.mcp_direct_kit import call, make_server, rpc

from karox6.cli import main
from karox6.mcp.protocol import McpServer
from karox6.mcp.redact import Redactor


def git_root(tmp_path, mode):
    server, direct = make_server(tmp_path, approval_mode=mode)
    # A fresh repository without remotes: the force push below can only fail.
    subprocess.run(["git", "init", "-q", str(direct.root)], check=True)
    return server, direct


PUSH = "git push --force origin main"


def test_destructive_command_needs_confirmation_when_asking(tmp_path):
    server, direct = git_root(tmp_path, "ask")
    shell = direct.shell_name

    async def go():
        text, error = await call(server, shell, command=PUSH)
        assert error
        assert text.startswith("Not executed")
        assert "git.push-force" in text
        assert PUSH in text
        assert "confirmed: true" in text
        text, error = await call(server, shell, command=PUSH, confirmed=True)
        assert "Not executed" not in text
        assert "[exit code: " in text  # it ran (and failed: there is no remote)
        await direct.shutdown()

    asyncio.run(go())


def test_confirmation_runs_only_the_refused_call_once(tmp_path):
    """confirmed: true cannot skip the refusal that tells the model to ask the user, nor
    confirm one command and run another, nor run a confirmed command twice."""
    server, direct = git_root(tmp_path, "ask")
    shell = direct.shell_name
    other = "git push --force origin other"

    async def go():
        text, _ = await call(server, shell, command=PUSH, confirmed=True)
        assert text.startswith("Not executed")  # never refused before: ask first
        text, _ = await call(server, shell, command=other, confirmed=True)
        assert text.startswith("Not executed")  # PUSH was refused, not this one
        text, _ = await call(server, shell, command=PUSH, confirmed=True)
        assert "[exit code: " in text
        text, _ = await call(server, shell, command=PUSH, confirmed=True)
        assert text.startswith("Not executed")  # the confirmation was used up
        await direct.shutdown()

    asyncio.run(go())


@pytest.mark.parametrize(("mode", "runs"), [("allow", True), ("deny", False)])
def test_destructive_command_under_allow_and_deny(tmp_path, mode, runs):
    server, direct = git_root(tmp_path, mode)

    async def go():
        text, _ = await call(server, direct.shell_name, command=PUSH, confirmed=True)
        assert ("[exit code: " in text) is runs
        assert ("Not executed" in text) is not runs
        await direct.shutdown()

    asyncio.run(go())


def test_paths_outside_the_root_are_refused(tmp_path):
    server, direct = make_server(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")

    async def go():
        for name, args in (
            ("read", {"file_path": str(outside)}),
            ("read", {"file_path": "../outside.txt"}),
            ("write", {"file_path": "../new.txt", "content": "x"}),
            ("grep", {"pattern": "secret", "path": str(tmp_path)}),
            (direct.shell_name, {"command": "echo hi", "workdir": str(tmp_path)}),
        ):
            text, error = await call(server, name, **args)
            assert error, (name, args)
            assert "outside the project root" in text, text
        assert not (tmp_path / "new.txt").exists()
        await direct.shutdown()

    asyncio.run(go())


def test_any_cwd_lifts_the_root(tmp_path):
    server, direct = make_server(tmp_path, any_path=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")

    async def go():
        text, error = await call(server, "read", file_path=str(outside))
        assert not error
        assert "1: secret" in text
        await direct.shutdown()

    asyncio.run(go())


FAKE_KEY = "sk-proj-" + "FAKE0fake" * 5  # fake: masked as an API key
MARKED_KEY = "[secret removed: API key]"


def test_secrets_are_masked_and_markers_never_written(tmp_path):
    server, direct = make_server(tmp_path)
    shell = direct.shell_name
    env_file = direct.root / ".env"
    env_file.write_text(f"DB_PASSWORD=fake0pass0\nOPENAI_API_KEY={FAKE_KEY}\n")
    original = env_file.read_text()
    with_env = McpServer(
        direct=direct, redactor=Redactor.from_env({"MY_SERVICE_TOKEN": "Fake0value0for0tests"})
    )
    plain = McpServer(direct=direct, redactor=None)

    async def go():
        text, error = await call(server, "read", file_path=".env")
        assert not error
        assert "1: DB_PASSWORD=[secret removed: password]" in text
        assert f"2: OPENAI_API_KEY={MARKED_KEY}" in text
        text, error = await call(server, shell, command="cat .env")
        assert not error
        assert FAKE_KEY not in text
        assert "fake0pass0" not in text
        text, _ = await call(with_env, shell, command="echo Fake0value0for0tests")
        assert text.startswith("[secret removed: $MY_SERVICE_TOKEN]")
        # A marker written back would replace the real value in the file: refused.
        for name, args in (
            ("write", {"file_path": ".env", "content": f"OPENAI_API_KEY={MARKED_KEY}\n"}),
            ("edit", {"file_path": ".env", "old_string": "x", "new_string": MARKED_KEY}),
            (shell, {"command": f"echo 'KEY={MARKED_KEY}' > .env"}),
        ):
            text, error = await call(server, name, **args)
            assert error, name
            assert text.startswith("Not executed: the arguments contain"), text
        assert env_file.read_text() == original
        text, error = await call(server, "grep", pattern="secret removed")  # read-only: fine
        assert not error
        init = await rpc(server, "initialize", {"protocolVersion": "2025-06-18"})
        assert "[secret removed: ...]" in init["result"]["instructions"]
        # Without a redactor (--no-redact) output and markers go through unchanged.
        text, _ = await call(plain, "read", file_path=".env")
        assert FAKE_KEY in text
        init = await rpc(plain, "initialize", {"protocolVersion": "2025-06-18"})
        assert "secret removed" not in init["result"]["instructions"]
        text, error = await call(plain, "write", file_path="notes.txt", content=MARKED_KEY)
        assert not error
        await direct.shutdown()

    asyncio.run(go())


def test_cli_masks_its_own_secrets(tmp_path, monkeypatch, capsys):
    """`karox mcp` masks the values of secret environment variables (taken before the key
    and token variables leave the environment) and its own access token; --no-redact
    turns masking off."""
    from karox6.mcp import transport

    servers = []

    class StopAtStart:
        def __init__(self, server, *, token, allowed_origins, **_):
            servers.append((server, token))

        async def start(self, host, port):
            raise OSError("stopped by the test")

    monkeypatch.setattr(transport, "HttpMcp", StopAtStart)
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))
    monkeypatch.delenv("KAROX_CONFIG", raising=False)
    monkeypatch.delenv("KAROX_MCP_TOKEN", raising=False)
    monkeypatch.setenv("KAROX_API_KEY", "Fake0api0key0value")
    monkeypatch.setenv("SOME_DB_PASSWORD", "Fake0db0pass0value")
    (tmp_path / "root").mkdir()
    argv = ["mcp", "--direct", "--http", "0", "--root", str(tmp_path / "root"), "--no-mcp"]
    assert main(argv) == 2
    assert "stopped by the test" in capsys.readouterr().err
    server, token = servers[-1]
    masked = server.redactor(f"a Fake0api0key0value b Fake0db0pass0value c /mcp/{token}")
    assert masked == (
        "a [secret removed: $KAROX_API_KEY] b [secret removed: $SOME_DB_PASSWORD] "
        "c /mcp/[secret removed: KaroX access token]"
    )
    monkeypatch.setenv("KAROX_API_KEY", "Fake0api0key0value")
    assert main([*argv, "--no-redact"]) == 2
    assert servers[-1][0].redactor is None
