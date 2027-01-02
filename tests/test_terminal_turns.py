"""Commands and turns in a real terminal."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

import pytest
from tests.fake_model import Reply
from tests.terminal_kit import (
    PUSH,
    Launcher,
    activity,
    launch,  # noqa: F401
    status,
    typed,
)

if sys.platform == "win32":
    pytest.importorskip("winpty")


def test_every_command_answers(launch: Launcher) -> None:
    launch.git_init()
    chat = launch.start([Reply(text="first answer"), Reply(text="second answer")])
    t = chat.term
    chat.say("/help", "Input & Shortcuts")
    t.key("pageup")  # the help is longer than this window: it scrolls like everything else
    t.wait("/init")  # not on the last page
    t.key("end")
    chat.say("/clear", "Type a task to start.")
    chat.say("/status", "messages   0")
    assert "context    0 / 400.0k (0%)" in t.text()  # the same number as the status bar
    chat.say("/cost", "requests   0")
    t.line("/model")  # the picker, with the fake server's list
    t.wait("Model (2)")
    t.key("esc")
    t.wait(lambda _s: "Model (2)" not in t.text())  # closed, nothing chosen
    chat.say("/approve", "dangerous commands: ask")
    chat.say("/reasoning show", "reasoning shown")
    chat.say("/sessions", "no saved sessions")
    chat.say("/diff", "no changes")
    chat.say("/compact", "nothing to compact yet")
    chat.say("/undo", "nothing to undo")
    chat.say("/redo", "nothing to redo")
    chat.say("/fork", "nothing to fork yet")
    chat.say("/mcp", "MCP servers are switched off for this chat (--no-mcp)")
    chat.say("/stauts", "unknown command /stauts; did you mean /status? /help lists commands")
    chat.turn("hello")
    assert "first answer" in t.text()
    chat.say("/status", "messages   2")
    chat.say("/cost", "requests   1")
    chat.say("/sessions", "  hello")
    first = next(line for line in t.lines() if line.startswith("* ")).split()[1]
    chat.say("/fork", f"a copy of {first} (2 messages)")
    chat.say("/new", "new session ")
    chat.say("/resume", "resumed ")
    chat.say("/model other-model", "model: other-model")
    t.wait(lambda _s: status(t).strip().startswith("other-model"))
    chat.say("/approve allow", "dangerous commands: allow")
    t.wait(lambda _s: status(t).rstrip().endswith("approvals allow"))
    chat.turn("again")
    assert chat.model.requests[-1]["model"] == "other-model"
    t.line("/quit")
    assert t.wait_exit() == 0


def test_key_is_hidden_and_setup_switches_the_model(launch: Launcher) -> None:
    chat = launch.start([Reply(text="answer from the new model")])
    t = chat.term
    t.line("/key")
    t.wait("Hidden input (not echoed)")
    t.send("sk-secret-value-12345")
    t.wait(lambda s: "*" * 21 in s)
    assert "sk-secret" not in t.text()
    t.key("enter")
    t.wait("key saved (encrypted for your user)")
    assert "sk-secret-value-12345" not in t.raw  # never written to the terminal at all
    assert b"sk-secret" not in (chat.home / "credentials").read_bytes()
    t.line("/key")
    t.wait("Hidden input")
    t.send("abc")
    t.key("esc")
    t.wait("key unchanged")
    t.line("/setup")
    t.wait("Provider (9)")
    t.key("esc")
    t.wait("setup cancelled")
    t.line("/setup")
    t.wait("Provider (9)")
    t.send("other")
    t.wait("Provider (1 of 9)")
    t.key("enter")
    t.wait("Server URL")
    t.line(chat.model.url)
    t.wait("Name for this provider")
    t.key("enter")
    t.wait("Hidden input")
    t.key("enter")
    t.wait("Model (2)")
    t.send("two")
    t.key("enter")
    t.wait("now using fake-two")
    t.line("/model")  # the picker starts on the current model
    t.wait("Model (2)")
    assert "128k · pictures" in t.text()  # what the list says about fake-two
    t.key("up")
    t.key("enter")
    t.wait("model: fake-one")
    t.line("/models")
    t.wait("1. fake-one *")
    t.line("/model 2")  # a number from the list shown last
    t.wait("model: fake-two")
    t.line("/model one")  # part of a name
    t.wait(lambda s: s.count("model: fake-one") >= 2)
    t.line("/model fake-two")
    t.wait(lambda s: s.count("model: fake-two") >= 2)
    t.line("/provider")
    t.wait("Provider (2)")  # the saved one and "+ another provider"
    assert ": fake-two (http://127.0.0.1:" in t.text()
    t.key("esc")
    t.wait(lambda _s: "Provider (2)" not in t.text())
    chat.turn("hi")
    assert chat.model.requests[-1]["model"] == "fake-two"
    assert chat.model.requests[-1]["messages"][-1]["content"] == "hi"


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_edit_shows_its_change_and_undo_takes_it_back(launch: Launcher) -> None:
    launch.git_init()
    edit = {
        "file_path": "hello.py",
        "old_string": "print('hi')",
        "new_string": "print('hello')\nprint('bye')",
    }
    replies = [
        Reply(reasoning="Look first.", calls=[("read", {"file_path": "hello.py"})]),
        Reply(calls=[("edit", edit)]),
        Reply(text="Changed the greeting."),
    ]
    chat = launch.start(replies)
    t = chat.term
    screen = chat.turn("change the greeting")
    assert "● read hello.py  ✓ 1 lines" in screen
    assert "● edit hello.py  ✓ +2 -1" in screen
    assert "      1 - print('hi')" in screen  # the change itself, numbered, under the call
    assert "      1 + print('hello')" in screen
    assert "      2 + print('bye')" in screen
    assert "1 file changed (/diff)" in screen
    chat.say("/diff", "+print('bye')")
    assert "1 file changed  +2 -1" in t.text()
    chat.say("/undo", "undid: change the greeting")
    t.wait("restored 1 file: hello.py")
    assert (chat.ws / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"
    t.wait(lambda _s: typed(t)[-1:] == ["› change the greeting"])  # back in the input line
    t.key("ctrl-c")  # clear it
    chat.say("/redo", "re-applied 1 file: hello.py")
    assert (chat.ws / "hello.py").read_text(encoding="utf-8") == "print('hello')\nprint('bye')\n"
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=chat.ws, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, check=True,
    ).stdout  # fmt: skip
    assert status.split() == ["M", "hello.py"]  # the user's repository saw nothing else


def test_approvals_yes_no_always_and_escape(launch: Launcher) -> None:
    replies = [
        Reply(calls=[PUSH]),
        Reply(text="tried"),
        Reply(calls=[PUSH]),
        Reply(text="refused, fine"),
        Reply(calls=[PUSH]),  # Esc at the question stops the turn
        Reply(calls=[PUSH]),
        Reply(calls=[PUSH]),  # after "always": no question
        Reply(text="done with always"),
    ]
    chat = launch.start(replies)
    t = chat.term
    t.line("push it")
    t.wait("Run it? [y/N/a = always]")
    assert "! Approval required: y run · n deny · a always · esc stop turn" in t.text()
    assert "rule: git.push-force" in t.text()
    t.line("y")
    t.wait("tried")
    assert "✗ exit " in t.text()  # it really ran (and failed: there is no remote)
    t.line("push again")
    t.wait("Approval required")  # shown only while a question is open
    t.line("n")
    t.wait("refused, fine")
    assert "✗ not run (rule git.push-force)" in t.text()
    t.line("push third")
    t.wait("Approval required")
    t.key("esc")
    t.wait("! stopped")
    t.wait_gone("Approval required")
    t.line("push fourth")
    t.wait("Approval required")
    t.line("a")
    t.wait("done with always")  # the second push of that turn asked nothing
    assert "Approval required" not in t.text()
    assert status(t).rstrip().endswith("approvals allow")


def test_escape_and_ctrl_c_stop_only_the_turn(launch: Launcher) -> None:
    replies = [
        Reply(text="alpha " * 300, chunk_size=12, chunk_delay=0.05),
        Reply(text="beta " * 300, chunk_size=10, chunk_delay=0.05),
        Reply(text="still here"),
    ]
    chat = launch.start(replies)
    t = chat.term
    for stops, (word, key) in enumerate((("alpha", "esc"), ("beta", "ctrl-c")), 1):
        t.line("go slowly")
        t.wait(f"{word} {word} {word}")  # the reply is streaming
        t.key(key)
        t.wait(lambda s, n=stops: s.count("! stopped") == n, 15)
        assert t.alive()
    chat.turn("are you there?")
    assert "still here" in t.text()
    # the stopped turns are in the history as the user's messages, without half a reply
    roles = [m["role"] for m in chat.model.requests[-1]["messages"]]
    assert roles.count("user") == 3


def test_a_message_typed_while_the_agent_works_waits_its_turn(launch: Launcher) -> None:
    replies = [
        Reply(text="slow " * 60, chunk_size=10, chunk_delay=0.05),
        Reply(text="answer to the queued one"),
    ]
    chat = launch.start(replies)
    t = chat.term
    t.line("first")
    t.wait("slow slow")
    t.send("queued while running")
    t.wait(lambda _s: typed(t)[-1:] == ["› queued while running"])  # typing is not blocked
    t.key("enter")
    t.wait("1 queued (esc clears)")  # and the message is not silently swallowed
    t.wait("answer to the queued one", 40)
    assert chat.last_user_message() == "queued while running"
    assert "queued" not in activity(t)


def test_effort_and_status_answer_while_the_answer_is_being_written(launch: Launcher) -> None:
    words = "".join(f"word{i} " + ("\n" if i % 8 == 7 else "") for i in range(160))
    chat = launch.start([Reply(text=words, chunk_size=6, chunk_delay=0.04)])
    t = chat.term
    # the test model's level is not known; the very first frame comes before the chat
    t.wait(lambda _s: " · effort default · " in status(t))
    t.line("write")
    t.wait("word9")
    t.line("/effort high")
    t.wait("reasoning effort: high")
    t.wait(lambda _s: " · effort high · " in status(t))
    t.line("/status")
    t.wait("dangerous  ask")
    assert "esc stop" in activity(t)  # the turn still runs
    assert "queued" not in activity(t)
    t.wait(lambda _s: chat.idle(), 40)
    assert "word159" in t.text()
    assert "stopped" not in t.text()


def test_alt_enter_while_the_agent_works_is_a_newline_not_a_stop(launch: Launcher) -> None:
    replies = [
        Reply(text="slow " * 60, chunk_size=10, chunk_delay=0.05),
        Reply(text="got both lines"),
    ]
    chat = launch.start(replies)
    t = chat.term
    t.line("first")
    t.wait("slow slow")
    t.send("top")
    time.sleep(0.3)
    t.send("\x1b\r")  # Alt+Enter: Escape and Enter in one read
    time.sleep(0.3)
    t.send("bottom")
    time.sleep(0.4)
    t.key("enter")
    t.wait("got both lines", 40)
    assert "! stopped" not in t.text()
    assert chat.last_user_message() == "top\nbottom"
