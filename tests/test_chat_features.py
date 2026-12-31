"""/undo, /redo, /fork, /init, /mcp and hints."""

from __future__ import annotations

import json
import shutil
import time
from types import SimpleNamespace

import pytest
from tests.chat_kit import chat
from tests.scripted import Turn

from karox6 import chat_features, chat_undo, cli_args
from karox6.chat_features import McpState, closest_command, diff_preview, mcp_report
from karox6.core.store import SessionStore
from karox6.tui_text import Palette, glyph_set

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
PLAIN = Palette(False)
GLYPH = glyph_set("utf-8")


def write_turn(path, content, reply="done"):
    return [Turn(calls=[("write", {"file_path": path, "content": content})]), Turn(text=reply)]


@needs_git
def test_undo_takes_back_the_turns_files_and_messages_and_redo_returns_them(tmp_path):
    back = []
    turns = [*write_turn("made.txt", "one\n"), *write_turn("made.txt", "two\n", "again")]
    lines = ["create it", "now change it", "/undo", "/undo", "/undo", "/redo", "/quit"]
    app, _, term, ws = chat(tmp_path, turns, lines, snapshots=True, prefill=back.append)
    # two undos took both turns back, the third had nothing left; one redo returned turn 1
    assert term.text.count("undid: ") == 2
    assert "undid: now change it" in term.text
    assert "undid: create it" in term.text
    assert "nothing to undo" in term.text
    assert "redid: create it" in term.text
    assert "restored 1 file: made.txt" in term.text
    assert "re-applied 1 file: made.txt" in term.text
    assert (ws / "made.txt").read_text(encoding="utf-8") == "one\n"
    assert back == ["now change it", "create it"]  # each undone message returns to the input
    roles = [m.role for m in app.session.messages]
    assert roles == ["user", "assistant", "tool", "assistant"]  # turn one only
    # what the log holds is what a later --resume sees
    saved = SessionStore.load(tmp_path / "home", app.session.session_id)
    assert [m.content for m in saved.messages if m.role == "user"] == ["create it"]


@needs_git
def test_the_model_does_not_see_an_undone_turn(tmp_path):
    turns = [*write_turn("a.txt", "x\n"), Turn(text="fresh answer")]
    _, provider, _, ws = chat(
        tmp_path, turns, ["make a.txt", "/undo", "something else", "/quit"], snapshots=True
    )
    assert not (ws / "a.txt").exists()
    assert [m.content for m in provider.requests[-1].messages] == ["something else"]


def slow_snapshots(monkeypatch, seconds, patience):
    """A busy computer: every snapshot takes ``seconds``; ``patience`` is how long the
    first change of a turn waits for the one before it."""
    from karox6.core.checkpoint import Checkpoints

    real = Checkpoints.snapshot

    def snapshot(self):
        time.sleep(seconds)
        return real(self)

    monkeypatch.setattr(Checkpoints, "snapshot", snapshot)
    monkeypatch.setattr(chat_undo, "SNAPSHOT_WAIT_S", 0.01)
    monkeypatch.setattr(chat_undo, "SNAPSHOT_CHANGE_WAIT_S", patience)


@needs_git
def test_the_first_change_waits_for_a_slow_snapshot(tmp_path, monkeypatch):
    slow_snapshots(monkeypatch, 0.4, 60)
    turns = [Turn(text="hello"), *write_turn("a.txt", "x\n")]
    app, _, term, ws = chat(
        tmp_path, turns, ["hi", "make a.txt", "/undo", "/undo", "/quit"], snapshots=True
    )
    assert not (ws / "a.txt").exists()
    assert "restored 1 file: a.txt" in term.text
    assert "no files to change" in term.text  # the turn that only answered
    assert "not recorded" not in term.text
    assert app.session.before_change is None


@needs_git
def test_a_snapshot_that_comes_too_late_is_said_at_once(tmp_path, monkeypatch):
    slow_snapshots(monkeypatch, 1.0, 0.01)
    _, _, term, ws = chat(
        tmp_path, write_turn("a.txt", "x\n"), ["make a.txt", "/undo", "/quit"], snapshots=True
    )
    warning = "/undo will not bring back the files of this turn"
    assert term.text.count(warning) == 1
    assert term.text.index(warning) < term.text.index("undid: make a.txt")
    assert "files were not recorded" in term.text
    assert (ws / "a.txt").exists()  # never moved to a state nobody recorded


@needs_git
def test_undo_leaves_a_file_the_user_changed_afterwards(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()

    def user_edits():
        (ws / "mine.txt").write_text("agent text\nand my own line\n", encoding="utf-8")

    turns = [
        Turn(
            calls=[
                ("write", {"file_path": "mine.txt", "content": "agent text\n"}),
                ("write", {"file_path": "other.txt", "content": "agent only\n"}),
            ]
        ),
        Turn(text="done"),
    ]
    _, _, term, _ = chat(
        tmp_path, turns, ["write both", user_edits, "/undo", "/quit"], snapshots=True
    )
    assert (ws / "mine.txt").read_text(encoding="utf-8") == "agent text\nand my own line\n"
    assert not (ws / "other.txt").exists()
    assert "restored 1 file: other.txt" in term.text
    assert "left alone (changed since): mine.txt" in term.text


def test_undo_without_snapshots_still_takes_back_the_messages(tmp_path):
    turns = write_turn("kept.txt", "stays\n")
    app, _, term, ws = chat(tmp_path, turns, ["make it", "/undo", "/redo", "/redo", "/quit"])
    assert (ws / "kept.txt").exists()  # nothing was recorded, so nothing is restored
    assert "files were not recorded" in term.text
    assert "nothing to redo" in term.text
    assert len(app.session.messages) == 4


@needs_git
def test_a_new_turn_clears_redo_and_new_or_resume_clear_undo(tmp_path):
    turns = [*write_turn("a.txt", "1\n"), Turn(text="second"), Turn(text="third")]
    lines = ["first", "/undo", "second", "/redo", "/new", "/undo", "third", "/quit"]
    _, _, term, _ = chat(tmp_path, turns, lines, snapshots=True)
    assert "nothing to redo" in term.text  # "second" was a new turn
    assert "nothing to undo" in term.text  # /new: the old session's turns are not this one's


def test_fork_continues_in_a_copy_and_leaves_the_original(tmp_path):
    turns = [Turn(text="first answer"), Turn(text="second answer")]
    app, provider, term, _ = chat(tmp_path, turns, ["/fork", "hello", "/fork", "more", "/quit"])
    assert "nothing to fork yet" in term.text
    home = tmp_path / "home"
    forked = app.session.session_id
    original = next(p.name for p in (home / "sessions").iterdir() if p.name != forked)
    assert f"forked: now in {forked}, a copy of {original} (2 messages)" in term.text
    assert f"/resume {original}" in term.text
    # the fork carries the conversation on...
    sent = [m.content for m in provider.requests[1].messages]
    assert sent == ["hello", "first answer", "more"]
    # ...the original keeps only what it had, and each resumes on its own
    assert [m.content for m in SessionStore.load(home, original).messages] == sent[:2]
    resumed = SessionStore.load(home, forked)
    assert [m.content for m in resumed.messages] == [*sent, "second answer"]
    assert resumed.usage.requests == 2  # the copied turn's usage and its own


def test_cli_flags_continue_and_fork():
    args = cli_args.build_parser({}).parse_args(["chat", "--model", "m", "--continue"])
    assert args.resume == "last"
    args = cli_args.build_parser({}).parse_args(
        ["chat", "--model", "m", "--fork", "last", "--no-undo"]
    )
    assert (args.fork, args.resume, args.no_undo) == ("last", None, True)


def test_init_asks_for_agents_md_and_is_named_in_undo(tmp_path):
    turns = [Turn(text="written"), Turn(text="written again")]
    _, provider, term, _ = chat(tmp_path, turns, ["/init", "/init the tests", "/undo", "/quit"])
    first = provider.requests[0].messages[-1].content
    assert first.startswith("Write an AGENTS.md file at the root of this project")
    assert "Pay special attention to" not in first
    assert provider.requests[1].messages[-1].content.endswith("Pay special attention to: the tests")
    assert "undid: /init the tests" in term.text


def test_diff_preview_numbers_lines_and_caps_long_changes():
    args = json.dumps(
        {"old_string": "a = 1\nb = 2\nc = 3", "new_string": "a = 1\nb = 20\nc = 3\nd = 4"}
    )
    assert diff_preview("edit", args, {"line": 10}) == [
        ("-", "   11 - b = 2"),
        ("+", "   11 + b = 20"),
        ("+", "   13 + d = 4"),
    ]
    assert diff_preview("edit", args, {}) == [
        ("-", "  - b = 2"),
        ("+", "  + b = 20"),
        ("+", "  + d = 4"),
    ]
    long = json.dumps({"old_string": "x", "new_string": "\n".join(f"line {i}" for i in range(20))})
    rows = diff_preview("agent-1/edit", long, {"line": 1}, limit=5)
    assert len(rows) == 6
    assert rows[-1] == ("…", "  … 16 more changed lines (/diff)")
    assert diff_preview("bash", args, {}) == []
    assert diff_preview("edit", "not json", {}) == []
    assert diff_preview("edit", "\x1b[2Jevil", {}) == []


def test_an_edit_shows_what_it_changed_under_its_line(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("import os\n\n\ndef main():\n    print('hi')\n", encoding="utf-8")
    edit = {"file_path": "app.py", "old_string": "print('hi')", "new_string": "print('hello')"}
    _, _, term, _ = chat(tmp_path, [Turn(calls=[("edit", edit)]), Turn(text="ok")], ["go", "/quit"])
    lines = term.text.splitlines()
    at = next(i for i, line in enumerate(lines) if "edit app.py" in line)
    assert "+1 -1" in lines[at]
    assert lines[at + 1] == "      5 - print('hi')"
    assert lines[at + 2] == "      5 + print('hello')"


def test_mcp_screen(tmp_path):
    assert "send one, then /mcp" in mcp_report(None, PLAIN, GLYPH)
    assert "--no-mcp" in mcp_report(McpState(path=None), PLAIN, GLYPH)
    config = tmp_path / "mcp.json"
    empty = mcp_report(McpState(path=config), PLAIN, GLYPH)
    assert "no MCP servers configured" in empty
    assert str(config) in empty
    assert '"mcpServers"' in empty
    servers = {
        "docs": {"command": "npx", "args": ["-y", "docs-server"], "env": {"TOKEN": "secret-1"}},
        "web": {"url": "https://mcp.example.test/mcp", "headers": {"Authorization": "secret-2"}},
        "off": {"command": "x", "disabled": True},
    }
    config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    tools = [{"name": "search", "description": "Search  the\ndocs"}, {"name": "open"}]
    handle = SimpleNamespace(name="docs", tools=tools, restarts=1)
    state = McpState(path=config, handles=[handle], failures={"web": "401 Unauthorized"})
    report = mcp_report(state, PLAIN, GLYPH)
    assert "✓ docs  connected, 2 tools, restarted 1x" in report
    assert "stdio: npx -y docs-server" in report
    assert "✗ web  failed: 401 Unauthorized" in report
    assert "http: https://mcp.example.test/mcp" in report
    assert "- off  disabled in the config" in report
    assert "secret" not in report  # no environment, no headers
    one = mcp_report(state, PLAIN, GLYPH, "docs")
    assert "mcp__docs__search  Search the docs" in one
    assert "mcp__docs__open" in one
    assert mcp_report(state, PLAIN, GLYPH, "web") == "web: not connected (401 Unauthorized)\n"
    assert "no MCP server named nope; configured: docs, web, off" in mcp_report(
        state, PLAIN, GLYPH, "nope"
    )


def test_a_mistyped_command_names_the_one_that_was_meant(tmp_path):
    names = ["/status", "/sessions", "/setup", "/help", "/undo", "/quit"]
    assert closest_command("/stauts", names) == "/status"
    assert closest_command("/hlp", names) == "/help"
    assert closest_command("/und", names) == "/undo"
    assert closest_command("/s", names) is None  # three commands start so
    assert closest_command("/zzzz", names) is None
    _, _, term, _ = chat(tmp_path, [], ["/stauts", "/zzzz", "/quit"])
    assert "unknown command /stauts; did you mean /status? /help lists commands" in term.text
    assert "unknown command /zzzz; /help lists commands" in term.text


def test_init_prompt_is_generic():
    text = chat_features.INIT_PROMPT.lower()
    assert "agents.md" in text
    assert "single test" in text
    assert "do not change any other file" in text


@needs_git
def test_a_redo_after_a_compaction_tells_the_model_the_files_are_back(tmp_path):
    turns = [Turn(text="hello " * 9000), *write_turn("a.txt", "x\n"), Turn(text="long " * 9000)]
    turns += [Turn(text="checkpoint"), Turn(text="ok")]
    _, provider, _, ws = chat(
        tmp_path,
        turns,
        ["hi", "make a.txt", "tell", "/compact", "/undo", "/undo", "/redo", "go on", "/quit"],
        snapshots=True,
    )
    assert (ws / "a.txt").exists()
    said = [m.content for m in provider.requests[-1].messages]
    undone = [i for i, text in enumerate(said) if "undid the last turn" in text]
    back = [i for i, text in enumerate(said) if "put that turn back" in text]
    assert undone
    assert back > undone
