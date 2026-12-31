"""What a chat writes, and that it is safe for the terminal."""

from __future__ import annotations

import asyncio
import io
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from tests.scripted import ApprovalTool, Turn
from tests.tui_kit import FakeTerm, make_app, tool_results

from karox6 import chat_render, cli
from karox6.chat_input import plain_read
from karox6.core import events as ev


def test_render_stream_and_events(tmp_path):
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term)
    app.view.show(ev.TextDelta("hel"))
    app.view.show(ev.TextDelta("lo"))
    app.view.show(ev.AssistantMessage(step=1, text="hello"))
    assert term.text == "hello\n"  # streamed text is not printed twice
    app.show_reasoning = True
    app.view.show(ev.ReasoningDelta("hmm"))
    app.view.show(ev.ToolStarted(call_id="1", name="bash", arguments='{"command": "ls -la"}'))
    app.view.show(
        ev.ToolFinished(
            call_id="1", name="bash", is_error=True, output="a\nboom\n", duration_ms=1500
        )
    )
    app.view.show(
        ev.ToolStarted(call_id="a:1", name="agent-1/read", arguments='{"file_path": "x"}')
    )
    app.view.show(
        ev.ToolFinished(
            call_id="a:1",
            name="agent-1/read",
            is_error=False,
            output="1: a\n2: b\n",
            duration_ms=10,
        )
    )
    app.view.show(ev.Retry(attempt=2, delay_s=4, error="429"))
    app.view.show(ev.ErrorEvent(code="x", message="bad"))
    text = term.text
    assert "thinking: hmm\n" in text
    assert "● bash ls -la  ✗ boom · 1.5s\n" in text
    assert "    ● agent-1/read x  ✓ 2 lines · 0.0s\n" in text
    assert "retry 2 in 4s: 429" in text
    assert "✗ error: bad" in text


@pytest.mark.parametrize("encoding", ["utf-8", "cp1251"])
def test_piped_chat_decodes_cyrillic_and_emits_no_terminal_controls(tmp_path, encoding):
    code = r"""
import sys
from karox6 import cli, cli_session
from tests.scripted import ScriptedProvider, Turn
provider = ScriptedProvider([Turn(text="\x1b[31mОтвет\x1b[0m")])
cli_session.provider = lambda args: provider
assert cli.main(["chat", "--model", "test", "--no-mcp", "--home", sys.argv[1]]) == 0
assert provider.requests[0].messages[0].content == "Привет мир"
"""
    env = {
        **os.environ,
        "PYTHONIOENCODING": "cp1251",
        "KAROX_CONFIG": str(tmp_path / "missing.toml"),
    }
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        input="Привет мир\r\n".encode(encoding),
        env=env,
        capture_output=True,
        check=True,
    )
    assert "Ответ" in result.stdout.decode().splitlines()
    assert b"\x1b" not in result.stdout


def test_legacy_console_output_and_no_color(monkeypatch):
    import io

    from karox6.chat_input import color_enabled, stdout_write

    class LegacyConsole(io.TextIOWrapper):
        def isatty(self):
            return True

    stream = LegacyConsole(io.BytesIO(), encoding="cp1251")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setenv("NO_COLOR", "1")
    cli.safe_streams()
    assert not color_enabled()
    stdout_write("Кириллица🙂")
    assert stream.buffer.getvalue().decode("cp1251") == "Кириллица?"


def test_a_key_is_read_from_a_pipe_like_every_other_answer(monkeypatch, capsys):
    """getpass on Windows reads the console even then, and a chat fed by a pipe hung."""
    import io

    from karox6.chat_input import secret_reader

    monkeypatch.setattr("getpass.getpass", lambda *a, **k: pytest.fail("asks the console"))
    monkeypatch.setattr("sys.stdin", io.StringIO("sk-1\n"))
    assert asyncio.run(secret_reader()("API key: ")) == "sk-1"


def test_piped_input_answers_no_question(tmp_path, monkeypatch):
    """The next line of a pipe is the next message: "a" allowed everything."""
    term = FakeTerm(["go", "/quit"])
    app, _ = make_app(
        tmp_path,
        [Turn(calls=[("danger", {})]), Turn(text="ok")],
        term,
        extra_tools=[ApprovalTool()],
    )
    app._read_answer = plain_read
    monkeypatch.setattr(sys, "stdin", io.StringIO("a\n"))
    asyncio.run(app.run())
    assert tool_results(app.session) == ["denied by user"]
    assert app.approval_mode != "allow"
    assert sys.stdin.read() == "a\n"


def test_a_model_cannot_write_control_codes_through_a_job_or_a_server(tmp_path):
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term)
    app.session = SimpleNamespace(
        jobs=SimpleNamespace(running_note=lambda: "1 (sleep 9 # \x1b[2J\x1b]0;x\x07)")
    )
    app.work._say_running()
    assert "\x1b[2J" not in term.text
    assert "sleep 9" in term.text


def test_an_exit_code_of_five_thousand_digits_can_be_shown():
    assert not chat_render._EXIT_CODE.findall("[exit code: " + "9" * 5000 + "]")
    assert chat_render._EXIT_CODE.findall("[exit code: 3]") == ["3"]
