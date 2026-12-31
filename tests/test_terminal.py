"""Start and exit in a real terminal."""

from __future__ import annotations

import sys
import time

import pytest
from tests.fake_model import Reply
from tests.terminal_kit import (
    PUSH,
    Launcher,
    launch,  # noqa: F401
    typed,
)

if sys.platform == "win32":
    pytest.importorskip("winpty")


ENTER_ALT, LEAVE_ALT = "\x1b[?1049h", "\x1b[?1049l"
LINE_MODE = {"echo": True, "line": True, "cr_as_lf": True}  # a POSIX terminal as a shell has it


# What an interrupt left on the user's screen when Python's own handler raised it somewhere
# in the start-up imports.
NOISE = ("Traceback", "Exception ignored", "KeyboardInterrupt", "never awaited")


def test_first_frame_alternate_screen_and_clean_exit(launch: Launcher) -> None:
    launch.git_init()
    chat = launch.start([], watch=("Type a task to start.", "approvals ask"))
    t = chat.term
    first = max(t.seen_at("Type a task to start."), t.seen_at("approvals ask"))
    assert first < 5.0  # the real figure is in docs/perf.md; this only guards a hang
    assert t.screen.alternate
    screen = t.lines()
    assert screen[0].startswith("╭─ KaroX ")
    assert "fake · openai-chat" in screen[1]
    assert screen[-1].strip().startswith("fake · effort default · ws (main)")
    assert screen[-1].rstrip().endswith("ctx ▱▱▱▱▱ 0% · approvals ask")
    assert typed(t) == ["›"]
    assert screen[-4].startswith("╭─")
    assert screen[-2].startswith("╰─")
    assert "enter send · alt+enter new line · / commands · @ files" in screen[-2]
    assert not screen[-5].strip()  # the activity line, blank between turns
    # The frame painted at start and the app's own first frame are the same picture.
    time.sleep(1.0)
    assert t.lines() == screen
    assert t.raw.count(ENTER_ALT) == 1  # entered once, not once per layer
    t.key("ctrl-d")
    assert t.wait_exit() == 0
    assert not t.screen.alternate
    assert (t.raw.count(ENTER_ALT), t.raw.count(LEAVE_ALT)) == (1, 1)
    # Back on the user's own screen: one line, how to come back; nothing of the chat left.
    assert "resume previous: karox chat --resume last" in t.text()
    assert "KaroX 6" not in t.text()
    assert "\x1b[?1000l" in t.raw  # mouse reporting is switched off again
    assert "\x1b[?2004l" in t.raw  # and bracketed paste
    # and the terminal handles typed keys itself again, as the shell expects
    assert t.input_mode() in (None, LINE_MODE)


def test_keys_typed_under_the_first_frame_reach_the_app_as_typed(launch: Launcher) -> None:
    """The first frame is on the screen before the app reads keys. A terminal in its line
    mode (POSIX) would handle what is typed in between itself: echo it over the frame and
    pass Enter on as Ctrl+J, a new line in the input box, so nothing would be sent."""
    chat = launch.start([Reply(text="pong")], ready=None, watch=("Type a task to start.",))
    t = chat.term
    t.seen_at("Type a task to start.")
    t.send("ping\r")  # typed at once, Enter included
    t.wait("pong")
    assert chat.last_user_message() == "ping"
    t.wait(lambda _s: chat.idle())
    t.key("ctrl-d")
    assert t.wait_exit() == 0
    assert t.input_mode() in (None, LINE_MODE)


def test_ctrl_c_under_the_first_frame_leaves_a_clean_terminal(launch: Launcher) -> None:
    """Ctrl+C while only the start-up frame is up (the app is still being imported) ends
    the start: the user's screen and the terminal's own input mode come back."""
    env = launch.interruptible()  # on Windows too: see term.ctrl_c_hook
    chat = launch.start([], ready=None, watch=("Type a task to start.",), env=env)
    t = chat.term
    t.seen_at("Type a task to start.")
    t.key("ctrl-c")
    # The terminal turns the key into an interrupt (the frame leaves that switched on) and
    # the start ends. If the app was already reading keys, the first Ctrl+C arms the exit.
    armed = "Press Ctrl+C again to exit."
    t.wait(lambda screen: not t.alive() or armed in screen, 15)
    if t.alive():
        t.key("ctrl-c")
    assert t.wait_exit() == 0
    assert not t.screen.alternate
    assert t.raw.count(ENTER_ALT) == t.raw.count(LEAVE_ALT) == 1
    assert t.input_mode() in (None, LINE_MODE)
    assert not [mark for mark in NOISE if mark in t.raw], t.raw


@pytest.mark.parametrize("how", ["plain", "exec", "callback"])
@pytest.mark.parametrize(
    "at",
    ["splash", "asyncio", "ssl", "karox6.tui_app"],
    ids=["before-the-frame", "under-the-frame", "inside-an-import", "loop-running"],
)
def test_an_interrupt_at_any_point_of_the_start_ends_it_cleanly(
    launch: Launcher, at: str, how: str
) -> None:
    """The race of the test above, without the race: the chat interrupts itself at an exact
    point of its start (as it first imports ``at``), in each of the ways that went wrong
    while Python's own handler raised KeyboardInterrupt there. Raised plainly before the
    event loop ran, it left the chat's coroutine unawaited and a warning on the user's
    screen, or a traceback when the frame was not painted yet; raised inside an `exec` of
    source text, the process returned 0 and was ended by the signal all the same; raised
    inside a callback, it was printed and dropped, so the key was lost and the chat stayed
    up. Now the start ends each time: exit 0, the user's screen and the terminal's input
    mode back, nothing printed."""
    chat = launch.start([], ready=None, env=launch.interruptible(f"{at}:{how}"))
    t = chat.term
    assert t.wait_exit(20) == 0
    assert not t.screen.alternate
    assert t.raw.count(ENTER_ALT) == t.raw.count(LEAVE_ALT) == 1
    assert t.input_mode() in (None, LINE_MODE)
    assert not [mark for mark in NOISE if mark in t.raw], t.raw


def test_ctrl_c_twice_leaves_and_names_the_session(launch: Launcher) -> None:
    chat = launch.start([Reply(text="pong")])
    chat.turn("ping")
    chat.term.key("ctrl-c")
    chat.term.wait("Press Ctrl+C again to exit.")
    chat.term.key("ctrl-c")
    assert chat.term.wait_exit() == 0
    out = chat.term.text()
    assert "(2 messages) — resume: karox chat --resume " in out.replace("\n", "")
    assert not chat.term.screen.alternate


def test_first_run_without_a_model_starts_with_setup(launch: Launcher) -> None:
    env = launch.env()
    del env["KAROX_API_KEY"]
    chat = launch.start([Reply(text="first answer")], model=False, ready="filter ›", env=env)
    t = chat.term
    t.wait("Provider (10)")  # the picker: presets and the no-key way, nothing saved yet
    t.send("other")  # typing filters the list
    t.wait("Provider (1 of 10)")
    t.key("enter")
    t.wait("Server URL")
    t.line(chat.model.url)
    t.wait("Name for this provider [localhost-")
    t.line("my box")
    t.wait("Hidden input")
    t.key("enter")  # a local server needs no key
    t.wait("Model (2)")  # the server's own list
    t.key("down")
    t.key("enter")
    t.wait("Type a task to start.")
    chat.turn("hi")
    assert "first answer" in t.text()
    config = (chat.home / "config.toml").read_text(encoding="utf-8")
    assert 'model = "fake-two"' in config
    assert chat.model.url in config
    assert "[profiles.my-box]" in config  # kept for /provider and /setup


def test_first_run_without_a_key_opens_the_chat_for_the_bridge(launch: Launcher) -> None:
    env = launch.env()
    del env["KAROX_API_KEY"]
    chat = launch.start([Reply(text="later answer")], model=False, ready="filter ›", env=env)
    t = chat.term
    t.wait("Provider (10)")
    t.send("no api key")
    t.wait("Provider (1 of 10)")
    t.key("enter")
    t.wait("lets ChatGPT or Claude work here.")  # the welcome card's hint
    t.wait(lambda _s: any("/bridge" in line for line in typed(t)))  # typed in, not sent
    t.key(*["backspace"] * len("/bridge"))
    t.line("hi")  # a task without a model: how to get one, no crash
    t.wait("No model here yet.")
    t.line("/status")  # a command that needs the agent says the same
    t.wait(lambda s: s.count("No model here yet.") == 2)
    assert not chat.model.requests
    t.line("/setup")  # a model added later becomes the chat's model
    t.wait("Provider (9)")
    t.send("other")
    t.key("enter")
    t.wait("Server URL")
    t.line(chat.model.url)
    t.wait("Name for this provider")
    t.key("enter")
    t.wait("Hidden input")
    t.key("enter")
    t.wait("Model (2)")
    t.key("enter")
    t.wait("Type a task to start.")
    chat.turn("hello")
    assert "later answer" in t.text()
    t.key("ctrl-d")
    assert t.wait_exit() == 0


def test_esc_in_the_first_setup_opens_the_chat_even_when_resuming(launch: Launcher) -> None:
    env = launch.env()
    del env["KAROX_API_KEY"]
    chat = launch.start(
        [Reply(text="x")], model=False, ready="filter ›", env=env, args=("--resume", "last")
    )
    t = chat.term
    t.wait("Provider (10)")
    t.send("openai")
    t.key("enter")
    t.wait("Get a key at https://platform.openai.com/api-keys")
    t.wait("Hidden input")
    t.key("esc")  # a step after the list: the chat still opens, without a model
    t.wait("lets ChatGPT or Claude work here.")
    t.wait(lambda _s: any("/bridge" in line for line in typed(t)))
    t.key(*["backspace"] * len("/bridge"))
    t.line("/new")  # the resumed session waits for a model; nothing crashed
    t.wait("No model here yet.")
    t.line("/setup")  # there is nothing to resume: said once, then a new session
    t.wait("Provider (9)")
    t.send("other")
    t.key("enter")
    t.wait("Server URL")
    t.line(chat.model.url)
    t.wait("Name for this provider")
    t.key("enter")
    t.wait("Hidden input")
    t.key("enter")
    t.wait("Model (2)")
    t.key("enter")
    t.wait("Type a task to start.")
    chat.turn("hello")
    assert "x" in t.text()
    t.line("/status")  # a session command works now (it used to retry the resume)
    t.wait("messages   2")
    t.key("ctrl-d")
    assert t.wait_exit() == 0


def test_inline_mode_stays_in_the_scrollback(launch: Launcher) -> None:
    chat = launch.start(
        [Reply(text="inline answer"), Reply(calls=[PUSH]), Reply(text="ok")], args=("--inline",)
    )
    t = chat.term
    chat.say("hello", "inline answer")
    t.wait("✓ completed")
    t.line("push")
    t.wait("Run it? [y/N/a = always]")
    t.line("n")
    t.wait("not run (rule git.push-force)")
    t.wait(lambda s: s.count("✓ completed") == 2)
    t.key("ctrl-d")
    assert t.wait_exit() == 0
    assert t.screen.alt_entered == 0  # never left the normal screen
    assert "inline answer" in t.text()  # so the conversation is still there after exit
