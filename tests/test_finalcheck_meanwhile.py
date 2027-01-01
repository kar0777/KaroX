"""A final check goes on beside the chat, and meanwhile something else happens there."""

import asyncio
import shutil
import time
from functools import partial
from types import SimpleNamespace

import pytest
from tests.finalcheck_kit import FIXED, fix
from tests.finalcheck_later_kit import BREAKS, chat, go, quick, related, started
from tests.fullscreen_kit import eventually, full_screen, timed
from tests.scripted import Turn

from karox6.chat_checks import REPAIR, LaterChecks
from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import FinalCheckTool, later

__all__ = ["quick"]

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def beside_chat(ctx):
    """What the checks need of a chat: what it says, the turns it starts, its jobs."""
    said, woken, jobs = [], [], []
    work = SimpleNamespace(
        turn_running=False,
        say=said.append,
        background=lambda _name, make: jobs.append(asyncio.ensure_future(make(None))),
    )
    session = SimpleNamespace(later=None, original=ctx.original)
    fake = SimpleNamespace(
        session=session, work=work, paint=lambda _style, text: text, glyph={"ok": "", "warn": "!"}
    )
    checks = LaterChecks(fake)
    checks.wake = woken.append
    session.later = ctx.later = later.Later(partial(checks._beside, session))
    return SimpleNamespace(work=work, said=said, woken=woken, jobs=jobs)


@timed
async def test_a_failure_during_a_turn_that_edits_is_not_lost(ctx, repo):
    fix(repo)
    now = beside_chat(ctx)
    await FinalCheckTool().run(related(repo, end=BREAKS), ctx)
    now.work.turn_running = True
    go(repo, "bad")
    await ctx.later.rest
    (repo / "lib.py").write_text("# a comment\n" + FIXED)
    now.work.turn_running = False
    await now.jobs[0]
    assert now.woken == [REPAIR]
    assert "test_slow.py::test_slow" in ctx.later.found


@timed
async def test_the_check_is_run_again_after_the_time_limit_of_its_turn(ctx, repo):
    fix(repo)
    now = beside_chat(ctx)
    await FinalCheckTool().run(related(repo), ctx)
    ctx.deadline = time.monotonic() - 1
    (repo / "lib.py").write_text("# a comment\n" + FIXED)
    go(repo, "good")
    await now.jobs[0]
    assert "final check passed, " in now.said[-1]
    assert not now.woken


@timed
async def test_a_change_taken_back_by_hand_starts_no_repair(ctx, repo):
    fix(repo)
    now = beside_chat(ctx)
    await FinalCheckTool().run(related(repo), ctx)
    (repo / "tests" / "test_lib.py").unlink()
    go(repo, "good")
    await now.jobs[0]
    assert "the tests it was about are gone" in now.said[-1]
    assert not now.woken


@timed
async def test_a_newer_check_keeps_the_original_code(ctx, repo):
    fix(repo)
    now = beside_chat(ctx)
    args = related(repo)
    await FinalCheckTool().run(args, ctx)
    now.work.turn_running = True
    go(repo, "good")
    await ctx.later.rest
    (repo / "go").unlink()
    (repo / "lib.py").write_text("# a comment\n" + FIXED)
    await FinalCheckTool().run(args, ctx)
    now.work.turn_running = False
    await now.jobs[0]
    assert ctx.later.running
    assert ctx.original.tree is not None
    go(repo, "good")
    await now.jobs[1]
    assert ctx.original.tree is None
    assert sum("final check passed" in line for line in now.said) == 1


@timed
async def test_an_edit_of_a_file_git_never_knew_is_an_edit(ctx, repo):
    (repo / "extra.py").write_text("x = 1\n")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    started(ctx)
    await FinalCheckTool().run(related(repo), ctx)
    assert await ctx.later.still_true()
    (repo / "extra.py").write_text("x = 10\n")
    assert not await ctx.later.still_true()
    ctx.later.stop()


@timed
async def test_without_the_original_code_the_end_is_waited_for(ctx, repo):
    fix(repo)
    ctx.original = None
    beside = started(ctx)
    asyncio.get_running_loop().call_later(3, go, repo, "good")
    out = await FinalCheckTool().run(related(repo) | {"new_tests": []}, ctx)
    assert "so far" not in out.content
    assert not beside


@timed
async def test_repeated_tests_are_no_good_news(ctx, repo):
    """The run is over and has a failure; what is repeated of it says nothing early."""
    fix(repo)
    beside = started(ctx)
    flaky = (
        "import pathlib, time\n\nran = pathlib.Path(__file__).with_suffix('.ran')\n\n\n"
        "def test_flaky():\n    first = not ran.exists()\n    ran.touch()\n    assert not first\n"
        "\n\ndef test_after():\n    time.sleep(0.8)\n"
    )
    (repo / "tests" / "test_flaky.py").write_text(flaky)
    args = {"related_tests": ["tests/test_flaky.py", "tests/test_lib.py"], "new_tests": []}
    out = await FinalCheckTool().run(related(repo) | args, ctx)
    assert "so far" not in out.content
    assert not beside


@timed
async def test_the_early_answer_keeps_the_warnings(ctx, repo):
    fix(repo)
    started(ctx)
    args = related(repo)
    args["related_tests"].append("tests/test_nowhere.py")
    early = await FinalCheckTool().run(args, ctx)
    assert "[final_check: passed so far" in early.content
    assert "left out of related_tests: tests/test_nowhere.py" in early.content
    ctx.later.stop()


@timed
async def test_undo_of_the_repair_keeps_the_failure(tmp_path):
    edit = {"file_path": "lib.py", "old_string": "def sub", "new_string": "# a - b\ndef sub"}
    after = [Turn(calls=[("edit", edit)]), Turn(text="It was my change."), Turn(text="I see.")]
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        ws, app, provider = chat(tmp_path, ui, after)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            go(ws, "bad")
            await eventually(lambda: "It was my change." in ui.transcript.plain_text, 10)
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/undo\r")
            await eventually(lambda: "undid: " in ui.transcript.plain_text, 5)
            await eventually(lambda: ui.mode == "prompt")
            assert not ui.input_buffer.text
            keys.send_text("what now?\r")
            await eventually(lambda: "I see." in ui.transcript.plain_text, 5)
            sent = [m.content for m in provider.requests[-1].messages]
            assert sum("It did not pass" in text for text in sent) == 1
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("\x04")
            await asyncio.wait_for(running, 5)


@timed
async def test_undo_of_a_question_keeps_the_check_and_a_new_chat_says_it_stops(tmp_path):
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        _ws, app, _ = chat(tmp_path, ui, [Turn(text="Because of a typo.")])
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("why?\r")
            await eventually(lambda: "of a typo." in ui.transcript.plain_text, 5)
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/undo\r")
            await eventually(lambda: "undid: " in ui.transcript.plain_text, 5)
            await eventually(lambda: ui.mode == "prompt")
            assert app.session.later.running
            keys.send_text("\x03")
            await eventually(lambda: not ui.input_buffer.text)
            keys.send_text("/new\r")
            await eventually(
                lambda: "stopped, the remaining tests were" in ui.transcript.plain_text, 5
            )
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("\x04")
            await asyncio.wait_for(running, 5)
