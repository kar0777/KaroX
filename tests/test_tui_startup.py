"""How a chat starts, resumes and replays."""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest
from tests.scripted import ScriptedProvider, Turn
from tests.tui_kit import FakeTerm, make_app

from karox6 import chat_input, cli, cli_session
from karox6.core.config import SessionConfig
from karox6.tui import ChatApp
from karox6.tui_text import glyph_set


def test_resume_last_skips_empty_and_current_sessions(tmp_path):
    from karox6.core.store import SessionStore

    term = FakeTerm(["used", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text="ok")], term)
    asyncio.run(app.run())
    used = app.session.session_id
    # A newer-looking, never-used session (what every chat start creates).
    term2 = FakeTerm(["/resume last", "/quit"])
    app2, _ = make_app(tmp_path, [], term2, session_kwargs={"session_id": "99999999-999999-ffffff"})
    assert SessionStore.latest(app2.config.home) == used
    asyncio.run(app2.run())
    assert app2.session.session_id == used


def test_cli_reaches_prompt_without_runtime_setup(tmp_path, monkeypatch):
    settings = tmp_path / "config.toml"
    settings.write_text('model = "configured"\n', encoding="utf-8")
    monkeypatch.setenv("KAROX_CONFIG", str(settings))
    monkeypatch.delenv("KAROX_MODEL", raising=False)
    captured = []
    lines = iter(("/help", "/clear", "/quit"))

    async def read(prompt):
        captured.append(prompt)
        return next(lines)

    def unexpected(*args, **kwargs):
        pytest.fail("runtime loaded before a task or session command")

    def terminal_io(history, *, workspace, home, skills=True):
        assert workspace == home == tmp_path.resolve()
        assert history == home / "chat_history"
        return read, read

    monkeypatch.setattr(chat_input, "terminal_io", terminal_io)
    monkeypatch.setattr(chat_input, "stdout_write", captured.append)
    monkeypatch.setattr(chat_input, "secret_reader", unexpected)
    monkeypatch.setattr(cli_session, "provider", unexpected)
    monkeypatch.setattr(cli_session, "mcp_tools", unexpected)
    assert cli.main(["chat", "--home", str(tmp_path), "--cwd", str(tmp_path)]) == 0
    assert "configured" in captured[0]
    assert captured.count(glyph_set(sys.stdout.encoding)["prompt"]) == 3
    assert not (tmp_path / "sessions").exists()


def test_cli_initializes_after_input_and_reuses_runtime(tmp_path, monkeypatch, capsys):

    timeline = []
    tasks = iter(("first task", "second task", "/quit"))
    provider = ScriptedProvider([Turn(text="first reply"), Turn(text="second reply")])

    async def read(prompt):
        task = next(tasks)
        timeline.append(task)
        return task

    def create_provider(args):
        timeline.append("provider")
        return provider

    async def connect(args, home, *, warn):
        timeline.append("mcp")
        warn("server unavailable\x1b[2J\n")
        return [], ["fake handle"]

    async def close(handles):
        assert handles == ["fake handle"]
        timeline.append("closed")

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(chat_input, "terminal_io", lambda history, **kwargs: (read, read))
    monkeypatch.setattr(cli_session, "provider", create_provider)
    monkeypatch.setattr(cli_session, "mcp_tools", connect)
    monkeypatch.setattr(cli_session, "close_mcp", close)
    assert cli.main(["chat", "--model", "test", "--home", str(tmp_path)]) == 0
    assert timeline == ["first task", "provider", "mcp", "second task", "/quit", "closed"]
    capture = capsys.readouterr()
    assert "server unavailable\n" in capture.out
    assert "\x1b" not in capture.out
    assert capture.err == ""
    assert [m.content for m in provider.requests[1].messages] == [
        "first task",
        "first reply",
        "second task",
    ]
    assert "You are in a chat with the user" in provider.requests[0].system


def test_cancelled_initialization_keeps_one_session_factory(tmp_path, monkeypatch):
    term = FakeTerm()
    provider = ScriptedProvider([Turn(text="after cancellation")])
    initializes = []

    async def initialize(app):
        initializes.append(app)
        return {}

    app = ChatApp(
        config=SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home"),
        provider=provider,
        read_line=term.read_line,
        write=term.write,
        initialize=initialize,
    )
    new_session = app._new_session
    release = threading.Event()
    built = []

    async def go():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def create(**kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5)
            built.append(new_session(**kwargs))
            return built[-1]

        monkeypatch.setattr(app, "_new_session", create)
        first = asyncio.create_task(app.turn("cancelled during preparation"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            first.cancel()
            assert await asyncio.wait_for(first, 2) == "cancelled"
        finally:
            release.set()
        assert await app.turn("continue") == "completed"

    asyncio.run(go())
    assert initializes == [app]
    assert built == [app.session]
    assert provider.requests[0].messages[0].content == "continue"


def test_resume_shows_the_conversation_where_it_stopped(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "notes.txt").write_text("alpha\n")
    first = [Turn(calls=[("read", {"file_path": "notes.txt"})]), Turn(text="It says alpha.")]
    term = FakeTerm(["what is in notes.txt?", "/quit"])
    app, _ = make_app(tmp_path, first, term)
    asyncio.run(app.run())

    term2 = FakeTerm(["/resume last", "/quit"])
    app2, _ = make_app(tmp_path, [], term2)
    asyncio.run(app2.run())
    shown = term2.text
    assert "› what is in notes.txt?" in shown
    assert "read notes.txt" in shown
    assert "It says alpha." in shown
    assert shown.index("what is in notes.txt?") < shown.index("It says alpha.")
    assert shown.index("It says alpha.") < shown.index("resumed ")

    # --resume at start shows it before the first prompt; only the last turns are shown
    term3 = FakeTerm(["/quit"])
    app3, _ = make_app(tmp_path, [], term3)
    app3._initialize = _resume_last(tmp_path)
    app3.replay_on_start = True
    asyncio.run(app3.run())
    assert "› what is in notes.txt?" in term3.text


def _resume_last(tmp_path):
    from karox6.core.store import resume_kwargs

    async def init(app):
        return resume_kwargs(tmp_path / "home", "last", workspace=tmp_path / "ws")

    return init


def test_replay_keeps_only_the_last_exchanges(tmp_path):
    turns = [Turn(text=f"answer {n}") for n in range(13)]
    term = FakeTerm([f"question {n}" for n in range(13)] + ["/quit"])
    app, _ = make_app(tmp_path, turns, term)
    asyncio.run(app.run())
    term2 = FakeTerm(["/resume last", "/quit"])
    app2, _ = make_app(tmp_path, [], term2)
    asyncio.run(app2.run())
    assert "… 6 earlier messages not shown" in term2.text
    assert "› question 2\n" not in term2.text
    assert "› question 3" in term2.text
    assert "answer 12" in term2.text


def test_replay_shows_a_failed_command_as_failed(tmp_path):
    turns = [Turn(calls=[("bash", {"command": "exit 3"})]), Turn(text="it failed")]
    term = FakeTerm(["run it", "/quit"])
    app, _ = make_app(tmp_path, turns, term)
    asyncio.run(app.run())
    assert "✗ exit 3" in term.text
    term2 = FakeTerm(["/resume last", "/quit"])
    app2, _ = make_app(tmp_path, [], term2)
    asyncio.run(app2.run())
    assert "✗ exit 3" in term2.text


def test_export_writes_the_conversation_as_markdown(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "notes.txt").write_text("alpha\n")
    turns = [Turn(calls=[("read", {"file_path": "notes.txt"})]), Turn(text="It says alpha.")]
    asked = "what is in \x1b]0;x\x07notes.txt?"
    term = FakeTerm(["/export", asked, "/export out/chat.md", "/quit"])
    app, _ = make_app(tmp_path, turns, term)
    asyncio.run(app.run())
    assert "nothing to export yet" in term.text
    text = (tmp_path / "ws" / "out" / "chat.md").read_text(encoding="utf-8")
    assert text.startswith(f"# KaroX session {app.session.session_id}")
    assert "## You\n\nwhat is in notes.txt?" in text
    assert "- `read` notes.txt" in text
    assert "## KaroX\n\nIt says alpha." in text
    assert "\x1b" not in text
