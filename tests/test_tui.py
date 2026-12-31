"""The inline chat: messages, commands, approvals, stopping a turn."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from tests.scripted import ApprovalTool, Turn
from tests.tui_kit import FakeTerm, make_app, tool_results

from karox6 import cli
from karox6.core import events as ev
from karox6.core.digest import brief
from karox6.core.store import CANCELLED_RESULT
from karox6.tools.base import ToolResult
from karox6.tui_text import Palette, glyph_set, short_path


class HangTool:
    name = "hang"
    description = "never finishes"
    parameters = {"type": "object", "properties": {}}
    read_only = True

    def __init__(self):
        self.started = asyncio.Event()

    async def run(self, args, ctx):
        self.started.set()
        await asyncio.sleep(3600)
        return ToolResult("unreachable")


def test_turns_share_history(tmp_path):
    term = FakeTerm(["hello", "and again", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="first answer"), Turn(text="second")], term)
    assert asyncio.run(app.run()) == 0
    assert "first answer" in term.text
    assert "second" in term.text
    assert term.text.count("✓ completed") == 2
    seen = [m.content for m in provider.requests[1].messages]
    assert seen == ["hello", "first answer", "and again"]


def test_welcome_card_shows_model_project_branch_and_keys(tmp_path):
    term = FakeTerm(["/quit"])
    app, _ = make_app(tmp_path, [], term)
    git = tmp_path / "ws" / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/feature-x\n", encoding="utf-8")
    asyncio.run(app.run())
    card = term.text.split("Type a task to start.")[0]
    for part in ("KaroX ", "test", "openai-chat", short_path(str(tmp_path / "ws")), "feature-x"):
        assert part in card
    for key in ("/ commands", "@ attach a file", "Alt+Enter", "Esc"):
        assert key in card
    lines = [ln for ln in card.splitlines() if ln.strip()]
    assert len(lines) >= 8
    assert len({len(ln) for ln in lines}) == 1  # the frame is closed and aligned


def test_multiline_input_without_an_editor(tmp_path, monkeypatch):
    lines, prompts = ["line one\\", "line two"], []

    def typed(prompt):
        prompts.append(prompt)
        if not lines:
            raise EOFError  # ends the chat
        return lines.pop(0)

    from karox6.chat_input import _plain_message

    monkeypatch.setattr("karox6.chat_input._plain_input", typed)
    app, _ = make_app(tmp_path, [Turn(text="ok")], FakeTerm())
    app.read_line = _plain_message
    asyncio.run(app.run())
    assert app.session.messages[0].content == "line one\nline two"
    assert prompts[0] == "› "
    assert prompts[1].strip() in ("…", "...")


def test_a_message_from_an_editor_keeps_its_last_backslash(tmp_path):
    term = FakeTerm(["look at D:\\dir\\"])
    app, _ = make_app(tmp_path, [Turn(text="ok")], term)
    asyncio.run(app.run())
    assert app.session.messages[0].content == "look at D:\\dir\\"


def test_the_model_list_is_asked_again_with_a_new_key(tmp_path, monkeypatch):
    from karox6.providers import catalog

    asked = []

    async def fetch(_name, _url, key, _home):
        asked.append(key)
        if key == "bad":
            raise catalog.CatalogError("HTTP 401")
        return ["m1"], {}

    monkeypatch.setattr(catalog, "fetch", fetch)
    app, _ = make_app(tmp_path, [], FakeTerm())
    app.provider = provider = SimpleNamespace(base_url="http://server/v1", api_key="bad")
    assert asyncio.run(app.models.provider_models()) is None
    assert asyncio.run(app.models.provider_models()) is None
    provider.api_key = "good"
    assert asyncio.run(app.models.provider_models()) == ["m1"]
    assert asked == ["bad", "good"]


def test_commands(tmp_path):
    lines = ["/help", "/status", "/approve deny", "/reasoning", "/bogus", "/new", "/exit"]
    term = FakeTerm(lines)
    app, _ = make_app(tmp_path, [], term)
    first = app.session.session_id
    asyncio.run(app.run())
    text = term.text
    assert "/diff" in text  # help
    assert f"session    {first}" in text
    assert "dangerous commands: deny" in text
    assert app.approval_mode == "deny"
    assert app.show_reasoning is True
    assert "unknown command /bogus" in text
    assert app.session.session_id != first
    assert f"new session {app.session.session_id}" in text


def test_approvals_ask_then_always(tmp_path):
    turns = [Turn(calls=[("danger", {})]), Turn(text="done")] * 4
    term = FakeTerm(["one", "two", "three", "four", "/quit"], answers=["n", "y", "a"])
    app, _ = make_app(tmp_path, turns, term, extra_tools=[ApprovalTool()])
    asyncio.run(app.run())
    assert tool_results(app.session) == ["denied by user", "ran", "ran", "ran"]
    assert term.answers == []  # the fourth call ran without asking
    assert app.approval_mode == "allow"
    assert "deletes files" in term.text


def test_deny_mode_refuses_without_asking(tmp_path):
    term = FakeTerm(["go", "/quit"])
    turns = [Turn(calls=[("danger", {})]), Turn(text="done")]
    app, _ = make_app(tmp_path, turns, term, extra_tools=[ApprovalTool()], approval_mode="deny")
    asyncio.run(app.run())
    assert tool_results(app.session) == ["denied by user"]
    assert "refused: rm -rf build" in term.text


def test_cancel_stops_only_the_turn(tmp_path):
    term = FakeTerm()
    turns = [Turn(calls=[("hang", {})]), Turn(text="after")]
    tool = HangTool()
    app, provider = make_app(tmp_path, turns, term, extra_tools=[tool])

    async def go():
        running = asyncio.create_task(app.turn("start"))
        await asyncio.wait_for(tool.started.wait(), 2)
        running.cancel()  # what Ctrl+C does to the main task
        assert await running == "cancelled"
        assert await app.turn("next") == "completed"

    asyncio.run(go())
    assert "! stopped" in term.text
    assert tool_results(app.session) == [CANCELLED_RESULT]
    roles = [m.role for m in provider.requests[1].messages]
    assert roles == ["user", "assistant", "tool", "user"]


def test_sigint_under_asyncio_run_stops_only_the_turn(tmp_path):
    """The real Ctrl+C path: asyncio.run turns SIGINT into cancelling the main task."""
    import signal

    term = FakeTerm()
    turns = [Turn(calls=[("hang", {})]), Turn(calls=[("hang", {})]), Turn(text="after")]
    tool = HangTool()
    app, _ = make_app(tmp_path, turns, term, extra_tools=[tool])

    async def main():
        loop = asyncio.get_running_loop()
        statuses = []
        for task in ("one", "two"):  # Ctrl+C twice: each stops only its turn
            tool.started.clear()
            running = asyncio.ensure_future(app.turn(task))
            await asyncio.wait_for(tool.started.wait(), 2)
            # Raised in the main thread, as a terminal's Ctrl+C is delivered to it.
            loop.call_later(0.05, signal.raise_signal, signal.SIGINT)
            statuses.append(await running)
        statuses.append(await app.turn("three"))
        return statuses

    before = signal.getsignal(signal.SIGINT)
    assert asyncio.run(main()) == ["cancelled", "cancelled", "completed"]
    assert term.text.count("! stopped") == 2
    assert signal.getsignal(signal.SIGINT) is before


def test_resume_and_sessions(tmp_path):
    term = FakeTerm(["remember me", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text="noted")], term)
    asyncio.run(app.run())
    saved = app.session.session_id

    term2 = FakeTerm(["/sessions", "/resume nope", "/resume last", "/quit"])
    app2, _ = make_app(tmp_path, [], term2)
    asyncio.run(app2.run())
    assert saved in term2.text
    assert "remember me" in term2.text
    assert "no session 'nope'" in term2.text
    assert app2.session.session_id == saved
    assert [m.content for m in app2.session.messages] == ["remember me", "noted"]


def test_diff(tmp_path):
    term = FakeTerm(["/diff", "/quit"])
    app, _ = make_app(tmp_path, [], term)
    ws = app.session.workspace
    asyncio.run(app.run())
    assert "not a git repository" in term.text

    def git(*args):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)

    git("init", "-q")
    (ws / "a.txt").write_text("old\n")
    git("add", "a.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    term = FakeTerm(["/diff", "/quit"])
    app, _ = make_app(tmp_path, [], term)
    asyncio.run(app.run())
    assert "no changes" in term.text
    (ws / "a.txt").write_text("new\n")
    (ws / "b.txt").write_text("fresh\n")
    term = FakeTerm(["/diff", "/quit"])
    app, _ = make_app(tmp_path, [], term)
    asyncio.run(app.run())
    assert "-old" in term.text
    assert "+new" in term.text
    assert "untracked:" in term.text
    assert "b.txt" in term.text


def test_system_notice_is_shown_in_full_not_cut_at_200_chars(tmp_path):
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term)
    text = (
        "no progress for a while; finish the current verification, "
        "then answer with what is done and what is still missing. "
        "Do not start a broad rewrite or repeat the same exploration. "
        + "the end of this notice must stay visible"
    )
    app.view.show(ev.Notice(kind="progress_guard", text=text))
    assert f"[progress_guard] {text}" in term.text


def test_progress_follows_parallel_calls_and_keeps_output_compact(tmp_path):
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term)
    app.work.started = 0
    app.view.show(ev.ToolStarted("a", "grep", "{}"))
    app.view.show(ev.ToolStarted("b", "read", "{}"))
    assert "Running grep, read" in app.work._progress()
    app.view.show(ev.ToolFinished("a", "grep", False, "x" * 50_000 + "\nsecond line", 10))
    assert "Running read" in app.work._progress()
    app.view.show(ev.ToolFinished("b", "read", False, "one\ntwo\n", 10))
    assert "Model thinking" in app.work._progress()
    assert len(term.text) < 240
    assert "second line" not in term.text
    assert "2 lines" in term.text


def test_stream_retains_deltas_and_ignores_non_printed_events(tmp_path):
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term)
    app.view.show(ev.TextDelta("hello "))
    assert term.text == "hello "
    app.view.show(ev.UsageUpdate(1, {}, {}, None, None))
    app.view.show(ev.TextDelta("world\n"))
    app.view.show(ev.AssistantMessage(step=1, text="hello world\n"))
    assert term.text == "hello world\n"
    app.view.show(ev.TextDelta("partial response"))
    app.view.show(ev.Retry(attempt=2, delay_s=1, error="retry"))
    app.view.show(ev.AssistantMessage(step=2, text="complete response"))
    assert term.text.endswith("complete response\n")


def test_effort_completion_copy_does_not_call_a_clamped_none_the_provider_default():
    from karox6.chat_commands import ARGUMENTS

    assert dict(ARGUMENTS["/effort"])["none"] == (
        "thinking off where supported; otherwise the lowest level or provider default"
    )


def test_helpers():
    assert Palette(True)("red", "x") == "\x1b[31mx\x1b[0m"
    assert Palette(False)("red", "x") == "x"
    assert glyph_set("cp1252")["tool"] == "*"
    assert glyph_set("utf-8")["tool"] == "●"
    assert brief('{"command": "a  b\\nc"}') == "a b c"
    assert brief("x" * 200, limit=10) == "xxxxxxx..."


def test_cli_chat_needs_model(monkeypatch, capsys):
    monkeypatch.delenv("KAROX_MODEL", raising=False)
    with pytest.raises(SystemExit) as exc:
        cli.main(["chat", "--model", ""])
    assert exc.value.code == 2
    assert cli.main([]) == 0  # not a TTY under pytest: help, not the chat
    assert "chat" in capsys.readouterr().out


def test_sessions_list_never_replays_control_sequences_from_a_title(tmp_path):
    term = FakeTerm(["hi \x1b]0;pwned\x07\x1b[2Jthere", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text="ok")], term)
    asyncio.run(app.run())

    term2 = FakeTerm(["/sessions", "/quit"])
    app2, _ = make_app(tmp_path, [], term2)
    asyncio.run(app2.run())
    line = next(x for x in term2.text.splitlines() if app.session.session_id in x)
    assert "hi " in line
    assert "there" in line
    assert "\x1b]0" not in line
    assert "\x1b[2J" not in line


def test_diff_without_git_shows_this_sessions_changes(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git unavailable")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    edit = {"file_path": "calc.py", "old_string": "a - b", "new_string": "a + b"}
    turns = [Turn(calls=[("read", {"file_path": "calc.py"})]), Turn(calls=[("edit", edit)])]
    term = FakeTerm(["fix it", "/diff", "/quit"])
    app, _ = make_app(tmp_path, [*turns, Turn(text="done")], term, snapshots=True)
    asyncio.run(app.run())
    assert "-    return a - b" in term.text
    assert "+    return a + b" in term.text
    assert "not a git repository" not in term.text
