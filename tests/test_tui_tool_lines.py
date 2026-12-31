"""How tool calls and their results are shown."""

from __future__ import annotations

import asyncio
import subprocess

from tests.tui_kit import FakeTerm, make_app

from karox6.chat_mentions import expand_file_mentions
from karox6.core import events as ev
from karox6.core.digest import brief, is_tool_failure, outcome


def test_compact_tool_output_exit_codes_parallel_and_answer_separation(tmp_path):
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term, color=True)

    # Non-zero shell exit code (is_error=False in ShellTool) renders as failure in red.
    app.view.show(ev.ToolStarted(call_id="1", name="bash", arguments='{"command": "pytest -q"}'))
    app.view.show(
        ev.ToolFinished(
            call_id="1",
            name="bash",
            is_error=False,
            output="1 failed\n[exit code: 1]",
            duration_ms=1400,
            meta={"exit_code": 1},
        )
    )
    # Edit shows coloured +N -M diff stats on one line.
    app.view.show(
        ev.ToolStarted(
            call_id="2",
            name="edit",
            arguments='{"file_path": "a.py", "old_string": "x = 1", "new_string": "x = 2\\ny = 3"}',
        )
    )
    app.view.show(
        ev.ToolFinished(
            call_id="2",
            name="edit",
            is_error=False,
            output="Edited a.py: replaced 1 occurrence.",
            duration_ms=20,
        )
    )
    # Parallel reads each get one clean line.
    app.view.show(ev.ToolStarted(call_id="3", name="read", arguments='{"file_path": "a.py"}'))
    app.view.show(ev.ToolStarted(call_id="4", name="read", arguments='{"file_path": "b.py"}'))
    app.view.show(
        ev.ToolFinished(
            call_id="3",
            name="read",
            is_error=False,
            output="<content>1: x\n</content>",
            duration_ms=10,
            meta={"lines": [1, 10], "total_lines": 10},
        )
    )
    app.view.show(
        ev.ToolFinished(
            call_id="4",
            name="read",
            is_error=False,
            output="<content>1: y\n</content>",
            duration_ms=15,
            meta={"lines": [1, 5], "total_lines": 25},
        )
    )
    # Final answer is separated by a blank line after tools.
    app.view.show(ev.TextDelta("All fixed."))
    app.view.show(ev.AssistantMessage(step=2, text="All fixed."))

    plain = term.text
    assert "\x1b[31m✗\x1b[0m" in plain
    assert "\x1b[31mexit 1 · 1 failed\x1b[0m" in plain
    assert "\x1b[32m+2\x1b[0m \x1b[31m-1\x1b[0m" in plain
    assert "10 lines" in plain
    assert "lines 1-5 of 25" in plain
    assert "\n\nAll fixed.\n" in plain


def test_digest_helpers_cover_read_glob_grep_and_shell():
    assert brief('{"file_paths": ["a.py", "b.py"]}') == "a.py, b.py"
    fail_shell = ev.ToolFinished(
        call_id="1",
        name="bash",
        is_error=False,
        output="oops\n[exit code: 2]",
        duration_ms=10,
        meta={"exit_code": 2},
    )
    assert is_tool_failure(fail_shell) is True
    assert outcome(fail_shell) == "exit 2 · oops"

    ok_shell = ev.ToolFinished(
        call_id="2",
        name="bash",
        is_error=False,
        output="ok\n[exit code: 0]",
        duration_ms=10,
        meta={"exit_code": 0},
    )
    assert is_tool_failure(ok_shell) is False
    assert outcome(ok_shell) == "exit 0 · ok"

    assert (
        outcome(
            ev.ToolFinished(
                call_id="3", name="glob", is_error=False, output="a.py\nb.py\n", duration_ms=5
            )
        )
        == "2 files"
    )
    assert (
        outcome(
            ev.ToolFinished(
                call_id="4",
                name="grep",
                is_error=False,
                output="a.py\nLine 1: foo\nLine 9: bar\n",
                duration_ms=5,
            )
        )
        == "2 matches"
    )


def test_colored_diff_summary_and_lines(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)

    git("init", "-q")
    (ws / "a.txt").write_text("old\n", encoding="utf-8")
    git("add", "a.txt")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    (ws / "a.txt").write_text("new1\nnew2\n", encoding="utf-8")

    term = FakeTerm(["/diff", "/quit"])
    app, _ = make_app(tmp_path, [], term, color=True)
    asyncio.run(app.run())

    assert "1 file changed" in term.text
    assert "\x1b[32m+2\x1b[0m" in term.text
    assert "\x1b[31m-1\x1b[0m" in term.text
    assert "\x1b[31m-old\x1b[0m" in term.text
    assert "\x1b[32m+new1\x1b[0m" in term.text
    assert "\x1b[36m@@" in term.text


def test_file_mention_cap_does_not_cut_a_utf8_character(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ru.txt").write_text("ab" + "Ж" * 10, encoding="utf-8")
    monkeypatch.setattr("karox6.chat_mentions.MENTION_MAX_BYTES", 5)  # "ab" + 1.5 characters
    res = expand_file_mentions("See @ru.txt", ws)
    assert "abЖ\n... [truncated" in res.text
    assert "\N{REPLACEMENT CHARACTER}" not in res.text


def test_outcome_skips_bare_tags_and_brackets():
    def done(name, output, **meta):
        return ev.ToolFinished(
            call_id="c", name=name, is_error=False, output=output, duration_ms=1, meta=meta
        )

    assert outcome(done("mcp__calc__add", '{\n  "sum": 42\n}')) == '"sum": 42'
    assert outcome(done("x", '<result id="1">\nthe answer\n</result>')) == "the answer"
    assert outcome(done("skill", '<skill name="fix">\nSteps', skill="fix")) == "loaded fix"
    assert outcome(done("x", "{}")) == ""  # noise alone says nothing


def test_shell_outcome_picks_the_last_meaningful_line_not_trailing_noise():
    done = ev.ToolFinished(
        call_id="c",
        name="bash",
        is_error=False,
        output="\n{\nfirst line\nMigration applied\n}\nCOMMIT;\nEXIT:0\n[exit code: 0]",
        duration_ms=10,
        meta={"exit_code": 0},
    )
    assert outcome(done) == "exit 0 · Migration applied"

    failed_tests = ev.ToolFinished(
        call_id="p",
        name="bash",
        is_error=False,
        output="=== test session starts ===\n1 failed in 0.1s\n[exit code: 1]",
        duration_ms=10,
        meta={"exit_code": 1},
    )
    assert outcome(failed_tests) == "exit 1 · 1 failed in 0.1s"

    noise_only = ev.ToolFinished(
        call_id="n",
        name="bash",
        is_error=False,
        output="{\n}\nCOMMIT;\nEXIT:0\n[exit code: 0]",
        duration_ms=10,
        meta={"exit_code": 0},
    )
    assert outcome(noise_only) == "exit 0"

    read = ev.ToolFinished(
        call_id="r", name="read", is_error=False, output="{\n}\nCOMMIT;", duration_ms=5
    )
    assert outcome(read) == "3 lines"


def test_error_outcomes_use_the_last_meaningful_line_and_are_never_empty():
    def shell(output: str, **meta):
        return ev.ToolFinished(
            call_id="e", name="bash", is_error=True, output=output, duration_ms=1, meta=meta
        )

    assert outcome(shell("Traceback (most recent call last):\nValueError: boom\n")) == (
        "ValueError: boom"
    )
    assert outcome(shell("a\nboom\n")) == "boom"
    assert outcome(shell("[exit code: 1]")) == "[exit code: 1]"
    assert outcome(shell("<error>")) == "<error>"
    assert outcome(shell("")) == "error"

    other = ev.ToolFinished(call_id="x", name="x", is_error=True, output="", duration_ms=1)
    assert outcome(other) == "error"
