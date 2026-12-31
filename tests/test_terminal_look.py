"""What the full screen looks like in a real terminal."""

from __future__ import annotations

import re
import sys
import time
from typing import Any

import pytest
from tests.fake_model import Reply
from tests.term import Terminal
from tests.terminal_kit import (
    Launcher,
    activity,
    launch,  # noqa: F401
    status,
    typed,
)

if sys.platform == "win32":
    pytest.importorskip("winpty")


def _cell(term: Terminal, text: str) -> Any:
    """The screen cell where ``text`` first starts (pyte's character with its colours)."""
    for y, line in enumerate(term.lines()):
        x = line.find(text)
        if x >= 0:
            return term.screen.buffer[y][x]
    raise AssertionError(f"{text!r} is not on the screen\n{term.dump()}")


def test_activity_line_and_keys_follow_the_turn(launch: Launcher) -> None:
    replies = [Reply(text="slow " * 80, chunk_size=8, chunk_delay=0.05), Reply(text="done")]
    chat = launch.start(replies, env=launch.env(COLORTERM="truecolor"))
    t = chat.term
    t.line("work")
    t.wait(lambda _s: "esc stop" in activity(t))
    line = activity(t)
    assert re.search(r"^ \S \S.* +\d+\.\ds · esc stop$", line.rstrip())  # spinner, phase
    assert (
        t.lines()[-2]
        .rstrip()
        .endswith(" enter queue a message · / commands · ctrl+o tool output ─╯")
    )
    t.wait(lambda _s: chat.idle(), 40)
    assert not activity(t).strip()
    assert "enter send" in t.lines()[-2]
    assert re.search(r" \d+\.\ds · approvals ask$", status(t).rstrip())  # the turn's time


def test_markdown_answers_are_formatted_on_screen(launch: Launcher) -> None:
    answer = (
        "## Result\n\nThe fix is **small**:\n\n- one `call`\n- two\n\n"
        "```python\ndef f():\n    return 1\n```\n\n| a | b |\n|---|---|\n| x | yy |\n"
    )
    chat = launch.start([Reply(text=answer, chunk_size=5)], env=launch.env(COLORTERM="truecolor"))
    t = chat.term
    screen = chat.turn("explain")
    for line in ("Result", "The fix is small:", "• one call", "• two", "```python"):
        assert line in screen
    assert "a │ b" in screen
    assert "──┼───" in screen
    assert "x │ yy" in screen
    assert _cell(t, "Result").bold
    assert _cell(t, "small").bold
    assert _cell(t, "call").fg not in ("default", _cell(t, "one").fg)  # inline code colour
    assert _cell(t, "def").fg != "default"  # code is coloured


def test_tool_output_is_folded_and_ctrl_o_unfolds_it(launch: Launcher) -> None:
    python = sys.executable.replace("\\", "/")  # the same in bash and PowerShell
    command = f"{python} -c \"for i in range(6): print('row %d' % i)\""
    replies = [Reply(calls=[("bash", {"command": command})]), Reply(text="ran it")]
    chat = launch.start(replies)
    t = chat.term
    chat.turn("run")
    t.wait("… 6 lines (ctrl+o to expand)")
    assert "row 2" not in t.text()
    # Where the line wraps depends on the length of the path: compare without any spaces.
    joined = "".join(t.text().split())
    assert re.search(r"●bash.*python.*✓exit0·row5·[0-9.]+s", joined)
    t.send("\x0f")  # Ctrl+O
    t.wait("└ row 0")
    assert all(f"    row {i}" in t.text() for i in range(1, 6))
    assert "ctrl+o to expand" not in t.text()
    t.send("\x0f")
    t.wait("… 6 lines (ctrl+o to expand)")
    assert "row 2" not in t.text()


def test_unfolded_tool_output_keeps_its_indentation(launch: Launcher) -> None:
    # Code and diffs printed by a command must keep their leading and inner spaces.
    python = sys.executable.replace("\\", "/")
    command = f"{python} -c \"print('top'); print('    four'); print('-    minus'); print('end')\""
    chat = launch.start([Reply(calls=[("bash", {"command": command})]), Reply(text="ran it")])
    t = chat.term
    chat.turn("run")
    t.wait("… 4 lines (ctrl+o to expand)")
    t.send("\x0f")  # Ctrl+O
    t.wait("└ top")
    screen = t.text()
    assert "        four" in screen  # 4 of the block + 4 of the output
    assert "    -    minus" in screen


def test_update_notice_in_the_conversation_and_the_status_bar(launch: Launcher) -> None:
    import json

    launch.home.mkdir(exist_ok=True)
    state = {
        "repo": "https://github.com/kar0777/KaroX.git",
        "branch": "karox6/main",
        "checked": time.time(),  # checked a moment ago: no network now
        "version": "99.0",
        "commit": "f" * 40,
    }
    (launch.home / "update-check.json").write_text(json.dumps(state), encoding="utf-8")
    chat = launch.start([], env=launch.env(KAROX_UPDATE_CHECK="1"))
    t = chat.term
    t.wait("version 99.0 is available: /update")
    t.wait(lambda _s: "↑ 99.0 /update" in status(t))


def test_without_the_check_nothing_is_said(launch: Launcher) -> None:
    import json

    launch.home.mkdir(exist_ok=True)
    state = {"repo": "https://github.com/kar0777/KaroX.git", "branch": "karox6/main"}
    state |= {"checked": time.time(), "version": "99.0", "commit": "f" * 40}
    (launch.home / "update-check.json").write_text(json.dumps(state), encoding="utf-8")
    chat = launch.start([])  # a source tree: the check stays off
    time.sleep(1.0)
    assert "99.0" not in chat.term.text()


@pytest.mark.parametrize(
    ("extra", "wanted", "unwanted"),
    [
        ({"COLORTERM": "truecolor"}, "\x1b[38;2;", ""),
        ({"KAROX_COLOR_DEPTH": "8"}, "38;5;", "38;2;"),
        ({"KAROX_COLOR_DEPTH": "4"}, "\x1b[", "38;[25];"),
        ({"NO_COLOR": "1"}, "╭─ KaroX", r"\x1b\[(?:[0-9;]*;)?(?:3[0-7]|38;[25])[;m]"),
        ({"COLORTERM": "truecolor", "KAROX_THEME": "light"}, "38;2;37;99;201", ""),
    ],
    ids=["truecolor", "256", "16", "no-color", "light"],
)
def test_colour_depths_and_themes(
    launch: Launcher, extra: dict[str, str], wanted: str, unwanted: str
) -> None:
    chat = launch.start([Reply(text="**bold** and `code`")], env=launch.env(**extra))
    t = chat.term
    chat.turn("hi")
    assert wanted in t.raw
    if unwanted:
        assert re.search(unwanted, t.raw) is None
    # without colours the answer's markdown stays as the model wrote it
    shown = "**bold** and `code`" if "NO_COLOR" in extra else "bold and code"
    assert shown in t.text()
    assert typed(t) == ["›"]


@pytest.mark.skipif(sys.platform != "win32", reason="the classic Windows console")
def test_classic_console_gets_symbols_its_fonts_have(launch: Launcher) -> None:
    env = {k: v for k, v in launch.env().items() if k not in ("TERM", "WT_SESSION")}
    replies = [Reply(calls=[("read", {"file_path": "hello.py"})]), Reply(text="read")]
    chat = launch.start(replies, env=env)
    screen = chat.turn("read it")
    assert "● read hello.py  √ 1 lines" in screen
    assert "✓" not in screen


def test_skills_are_found_before_the_first_message(launch: Launcher) -> None:
    """The chat's session starts with the first message; /skills and /NAME must not wait."""
    folder = launch.ws / ".karox" / "skills" / "tidy-up"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: tidy-up\ndescription: tidy the project\n---\nTidy.\n", encoding="utf-8"
    )
    nobody = str(launch.tmp / "nobody")
    chat = launch.start([], env=launch.env(KAROX_SKILLS="1", USERPROFILE=nobody, HOME=nobody))
    t = chat.term
    t.wait("Type a task")
    t.line("/skills")
    t.wait("/tidy-up")
    t.wait("tidy the project")
