"""final_check in a chat: the answer comes early, the remaining tests go on beside it."""

import asyncio
import shutil

import pytest
from tests.finalcheck_kit import NEW as LAST
from tests.finalcheck_kit import PY, TESTS, fix, git
from tests.fullscreen_kit import eventually, full_screen, make_full_app, timed
from tests.scripted import Turn

from karox6.chat_checks import REPAIR
from karox6.tools.finalcheck import FinalCheckTool, later

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

NEW = {"python": PY, "new_tests": ["tests/test_lib.py::test_sub"]}
SLOW = "import pathlib, time\n\n\ndef test_quick():\n    pass\n\n\ndef test_slow():\n"
WAIT = "    go = pathlib.Path({!r})\n    while not go.exists():\n        time.sleep(0.05)\n"

BREAKS = (  # with "bad" in the file: passes on the original code only
    "    from lib import sub\n\n    assert go.read_text() == 'good' or sub(3, 1) == -2\n"
)


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(later, "PATIENCE_S", 0.2)
    monkeypatch.setattr(later, "POLL_S", 0.1)
    monkeypatch.setattr("karox6.tools.finalcheck.check.room", lambda: True)


def related(ws, end="", start=""):
    """Tests the last of which ends when the file ``go`` is there."""
    wait = WAIT.format((ws / "go").as_posix())  # the copy of the original code has no such file
    (ws / "tests" / "test_slow.py").write_text(start + SLOW + wait + end)
    return {**NEW, "related_tests": ["tests/test_slow.py"]}


def started(ctx):
    beside = []
    ctx.later = later.Later(beside.append)
    return beside


@timed
async def test_the_model_hears_good_news_early_and_the_rest_goes_on(ctx, repo):
    fix(repo)
    beside = started(ctx)
    early = await FinalCheckTool().run(related(repo), ctx)
    assert "1 fail there, so they show the change" in early.content
    assert "Related tests so far: 1 passed. The remaining tests go on" in early.content
    assert " M lib.py" in early.content
    assert ctx.later.running
    assert len(beside) == 1
    (repo / "go").touch()
    end = await beside[0]
    assert end.meta["final_check"]
    assert "[final_check: passed, " in end.content
    assert "so far" not in end.content
    assert await ctx.later.still_true()
    (repo / "lib.py").write_text("broken = 1\n")
    assert not await ctx.later.still_true()


@timed
async def test_new_tests_run_before_slow_ones_of_the_same_directory(ctx, repo):
    """What a model asks for: its new test and all of `tests`, slow files before its own."""
    fix(repo, tests=TESTS.partition("\n\n\ndef test_old")[0] + LAST)
    beside = started(ctx)
    related(repo)
    (repo / "tests" / "test_slow.py").rename(repo / "tests" / "test_a_slow.py")
    early = await FinalCheckTool().run({**NEW, "related_tests": ["tests"]}, ctx)
    assert "[final_check: passed so far" in early.content
    (repo / "go").touch()
    assert "All tests on your change: 4 passed" in (await beside[0]).content


@pytest.mark.parametrize("case", ["a failure", "a weak new test", "patient"])
@timed
async def test_anything_else_is_waited_for(ctx, repo, case):
    weak = "\n\ndef test_sub():\n    assert add(2, 2) == 4\n"
    fix(repo, **({"tests": TESTS + weak} if case == "a weak new test" else {}))
    beside = started(ctx)
    ctx.later.patient = case == "patient"
    args = related(repo, start="def test_bad():\n    assert 0\n" if case == "a failure" else "")
    asyncio.get_running_loop().call_later(3, (repo / "go").touch)
    out = await FinalCheckTool().run(args, ctx)
    assert "so far" not in out.content
    assert "[final_check: " in out.content
    assert not beside


@timed
async def test_a_second_check_and_a_stop_end_the_first(ctx, repo):
    fix(repo)
    beside = started(ctx)
    await FinalCheckTool().run(related(repo), ctx)
    await FinalCheckTool().run(related(repo), ctx)
    await asyncio.gather(beside[0], return_exceptions=True)
    assert beside[0].cancelled()
    assert not beside[1].done()
    ctx.later.stop()
    await asyncio.gather(beside[1], return_exceptions=True)
    assert not ctx.later.running


def go(ws, text):
    (ws / "gone").write_text(text)
    (ws / "gone").rename(ws / "go")  # there with its text, or not at all


def chat(tmp_path, ui, after):
    """A project in git and a model that fixes it, checks it and answers."""
    ws = tmp_path / "ws"
    (ws / "tests").mkdir(parents=True)
    (ws / "lib.py").write_text("def sub(a, b):\n    return b - a\n")
    (ws / "tests" / "conftest.py").write_text(
        "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\n"
    )
    args = related(ws, end=BREAKS)
    (ws / ".gitignore").write_text("__pycache__/\ngo\ngone\n")
    git(ws, "init", "-q")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "base")
    test = "from lib import sub\n\n\ndef test_sub():\n    assert sub(3, 1) == 2\n"
    fixed = {"file_path": "lib.py", "content": "def sub(a, b):\n    return a - b\n"}
    turns = [
        Turn(calls=[("read", {"file_path": "lib.py"})]),
        Turn(
            calls=[("write", fixed), ("write", {"file_path": "tests/test_lib.py", "content": test})]
        ),
        Turn(calls=[("final_check", args)]),
        Turn(text="Fixed; the remaining tests still run."),
        *after,
    ]
    return ws, *make_full_app(
        tmp_path, turns, ui, config_kwargs={"final_check": True, "chat": True}
    )


@timed
async def test_a_late_failure_starts_a_repair_and_leaves_the_draft_alone(tmp_path):
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        ws, app, provider = chat(tmp_path, ui, [Turn(text="It was a flaky file.")])
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            await eventually(lambda: ui.mode == "prompt")
            assert app.session.original.tree is not None  # the check still needs it
            keys.send_text("half a mess")
            await eventually(lambda: ui.input_buffer.text == "half a mess")
            go(ws, "bad")
            await eventually(lambda: "flaky file" in ui.transcript.plain_text, 10)
            assert ui.input_buffer.text == "half a mess"
            sent = provider.requests[-1].messages[-1].content
            assert "It did not pass" in sent
            assert "test_slow.py::test_slow" in sent
            assert REPAIR in ui.transcript.plain_text
            assert "[The user has not" not in (ui.transcript.plain_text)
            assert app.session.later.patient  # no chain of repairs
            await eventually(lambda: app.session.original.tree is None)
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("\x03")
            await eventually(lambda: not ui.input_buffer.text)
            keys.send_text("\x04")
            await asyncio.wait_for(running, 5)


@timed
async def test_an_edit_after_the_answer_does_not_hide_the_failure(tmp_path):
    """Seen live: the model touched up a docstring, and the result was thrown away."""
    docs = {"file_path": "lib.py", "old_string": "def sub", "new_string": "# a - b\ndef sub"}
    after = [Turn(text="It was my change.")]
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        ws, app, provider = chat(tmp_path, ui, after)
        provider.turns.insert(3, Turn(calls=[("edit", docs)]))
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            await eventually(lambda: "tests go on; you hear" in ui.transcript.plain_text)
            go(ws, "bad")
            await eventually(lambda: "It was my change." in ui.transcript.plain_text, 10)
            assert "test_slow.py::test_slow" in provider.requests[-1].messages[-1].content
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("\x04")
            await asyncio.wait_for(running, 5)


@timed
async def test_undo_ends_the_check_of_what_it_takes_back(tmp_path):
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        ws, app, provider = chat(tmp_path, ui, [])
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/undo\r")
            await eventually(lambda: "undid: " in ui.transcript.plain_text, 5)
            go(ws, "bad")
            await eventually(lambda: not app.work.jobs())
            assert len(provider.requests) == 4
            assert "final check FAILED" not in ui.transcript.plain_text
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("\x03")
            await eventually(lambda: not ui.input_buffer.text)
            keys.send_text("\x04")
            await asyncio.wait_for(running, 5)


@timed
async def test_a_late_pass_is_one_line_and_costs_no_request(tmp_path):
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        ws, app, provider = chat(tmp_path, ui, [])
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            go(ws, "good")
            await eventually(lambda: "final check passed, " in ui.transcript.plain_text, 10)
            await eventually(lambda: ui.mode == "prompt")
            assert len(provider.requests) == 4
            keys.send_text("\x04")
            await asyncio.wait_for(running, 5)


@timed
async def test_leaving_the_chat_ends_the_check(tmp_path):
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
        _ws, app, _ = chat(tmp_path, ui, [])
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("fix sub\r")
            await eventually(lambda: "still run." in ui.transcript.plain_text, 10)
            await eventually(lambda: ui.mode == "prompt")
            assert app.session.later.running
            keys.send_text("\x04")
            await asyncio.wait_for(running, 8)
            assert not app.session.later.running
            assert app.session.original.tree is None
