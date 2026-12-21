import asyncio
import json
import shlex
import sys

import pytest

from karox6.tools import testclock
from karox6.tools.fs import EditTool, WriteTool
from karox6.tools.jobs import JobOutputTool
from karox6.tools.shell import ShellTool
from karox6.tools.syntaxcheck import syntax_note
from karox6.tools.testclock import TestClock, broad, human, signature


@pytest.mark.parametrize(
    ("command", "sig", "is_broad"),
    [
        ("cd /t && timeout 900 python -m pytest tests -q 2>&1 | tail -8", "pytest tests", True),
        ("python -m pytest -q -n auto 2>&1 | grep -E 'passed'", "pytest <all>", True),
        ("pytest tests/test_a.py::test_x -q", "pytest tests/test_a.py::test_x", False),
        ("pytest tests/test_a.py -p no:cacheprovider", "pytest tests/test_a.py", False),
        ('pytest -k "foo and bar" -x', "pytest -k foo and bar", False),
        ('pytest -k "x > 1"', "pytest -k x > 1", False),
        ("pytest tests/io tests/catalog", "pytest tests/catalog tests/io", True),
        ("pytest -s tests/test_a.py", "pytest tests/test_a.py", False),
        ("pytest --cov tests/test_a.py", "pytest tests/test_a.py", False),
        ("pytest .", "pytest .", True),
        ("pytest -m unit", "pytest -m unit", True),
        ("pytest --lf", "pytest --lf", False),
        ("python -m unittest discover -s tests -t .", "unittest -s tests", True),
        ("python -m unittest tests.test_executor", "unittest tests.test_executor", False),
        ("tox -e py312", "tox -e py312", True),
        ("nox -s lint", "nox -s lint", True),
        ("git stash -q && pytest test/ -q; git stash pop", "pytest test", True),
        ("yes | pytest a.py", "pytest a.py", False),
        ("pytest a.py &>out", "pytest a.py", False),
        ("uv run pytest tests", "pytest tests", True),
        ("PYTHONPATH=src python -m pytest tests/x.py -q", "pytest tests/x.py", False),
        (".venv\\Scripts\\pytest.exe tests\\test_a.py", "pytest tests/test_a.py", False),
        ("ls -la && git status", None, None),
        ("git grep pytest tests/", None, None),
        ("pip install pytest", None, None),
        ("pytest --version", None, None),
        ("pytest --collect-only -q", None, None),
        ("echo pytest tests", None, None),
        ("cat docs/pytest.md", None, None),
    ],
)
def test_signature(command, sig, is_broad):
    assert signature(command) == sig
    if sig is not None:
        assert broad(sig) is is_broad


def test_signature_keeps_the_directory():
    assert signature("pytest", "pkg/a") == "pytest <all> @pkg/a"
    assert broad("pytest <all> @pkg/a")


def test_human():
    assert human(42.4) == "42 s"
    assert human(185) == "3 min 05 s"
    assert human(725) == "12 min"


def test_notes_and_memory_between_sessions(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    clock = TestClock.create(tmp_path / "home", ws)
    assert clock.finished_note("pytest tests -q", 30) == ""  # quick: recorded, no word
    first = clock.finished_note("pytest tests -q", 300)  # first slow run: the broad tip
    assert "this test run took 5 min 00 s, and each repeat costs about as much" in first
    assert "test files of the code you change" in first
    again = clock.finished_note("pytest tests", 200)
    assert "its 3 runs in this session took 8 min 50 s in all" in again
    assert clock.finished_note("pytest tests/test_a.py", 200) == (
        "\n[KaroX test clock: this test command took 3 min 20 s.]"
    )
    assert clock.finished_note("echo hi", 999) == ""
    assert clock.finished_note("pytest", 480, ws / "sub") != ""
    assert clock.last("pytest <all> @sub") == 480

    later = TestClock.create(tmp_path / "home", ws)  # a new session in the same project
    assert later.last("pytest tests") == 200  # median of 30, 300, 200
    assert later.background_note("pytest tests 2>&1 | tail", 120) == (
        "\n[KaroX test clock: this test command took 3 min 20 s before, so about 1 min 20 s more.]"
    )
    assert later.running_hint("pytest tests") == "; it took 3 min 20 s before"
    assert later.background_note("pytest tests/other.py", 120) == ""  # never timed
    assert later.background_note("pytest", 10) == ""  # timed in another directory
    other = TestClock.create(tmp_path / "home", tmp_path)  # another project
    assert other.last("pytest tests") is None


def test_sessions_merge_into_one_file(tmp_path):
    one = TestClock.create(tmp_path, tmp_path)
    two = TestClock.create(tmp_path, tmp_path)
    one.record("pytest a.py", 1.0)
    two.record("pytest b.py", 2.0)
    merged = TestClock.create(tmp_path, tmp_path).known
    assert merged == {"pytest a.py": [1.0], "pytest b.py": [2.0]}


def test_memory_is_bounded_and_survives_a_bad_file(tmp_path):
    clock = TestClock.create(tmp_path, tmp_path)
    for i in range(8):
        clock.record("pytest <all>", float(i))
    assert clock.known["pytest <all>"] == [3.0, 4.0, 5.0, 6.0, 7.0]
    assert clock.path is not None
    data = json.loads(clock.path.read_text(encoding="utf-8"))
    assert data["runs"]["pytest <all>"] == [3.0, 4.0, 5.0, 6.0, 7.0]
    clock.path.write_text("{not json", encoding="utf-8")
    assert TestClock.create(tmp_path, tmp_path).known == {}


def _py(code):
    return f"{shlex.quote(sys.executable.replace(chr(92), '/'))} -c {shlex.quote(code)}"


def _pytest(ctx, seconds):
    (ctx.workspace / "test_slow.py").write_text(
        f"import time\n\ndef test_slow():\n    time.sleep({seconds})\n", encoding="utf-8"
    )
    exe = shlex.quote(sys.executable.replace(chr(92), "/"))
    return f"{exe} -m pytest -q -p no:cacheprovider test_slow.py"


def test_shell_and_job_notes(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(testclock, "SLOW_S", 0.2)
    ctx.test_clock = TestClock.create(tmp_path / "home", ctx.workspace)
    tool = ShellTool(ctx.shell)
    first = asyncio.run(tool.run({"command": _pytest(ctx, 0.3)}, ctx))
    assert "1 passed" in first.content
    assert "[KaroX test clock: this test command took" in first.content

    async def background():
        moved = await tool.run({"command": _pytest(ctx, 3), "timeout": 1000}, ctx)
        assert "moved to background" in moved.content
        assert "[KaroX test clock: this test command took" in moved.content
        assert "before" in moved.content
        done = await JobOutputTool().run({"job_id": moved.meta["job_id"], "wait": True}, ctx)
        assert "runs in this session took" in done.content
        again = await JobOutputTool().run({"job_id": moved.meta["job_id"]}, ctx)
        assert "test clock" not in again.content  # once per run

    asyncio.run(background())
    runs = ctx.test_clock.session["pytest test_slow.py"]
    assert len(runs) == 2
    assert runs[1] >= 2.5  # the whole run, not the time until it went to the background


def test_off_by_default(ctx):
    result = asyncio.run(ShellTool(ctx.shell).run({"command": _pytest(ctx, 0)}, ctx))
    assert "test clock" not in result.content


@pytest.mark.parametrize(
    ("name", "before", "after", "broken"),
    [
        ("a.py", "x = 1\n", "x = (1\n", "SyntaxError at line 1"),
        ("a.py", "def f():\n    return 1\n", "def f():\nreturn 1\n", "IndentationError at line 2"),
        ("a.py", "print 'py2'\n", "print 'still py2'\n", None),  # did not parse before
        ("a.py", "# -*- coding: utf-8 -*-\nx = 1\n", "# -*- coding: utf-8 -*-\nx = 2\n", None),
        ("a.py", "\ufeffx = 1\n", "\ufeffx = 2\n", None),  # a BOM is not an error
        ("a.py", "x = 1\n", "x = 2\n", None),
        ("c.json", '{"a": 1}', '{"a": 1,}', "invalid JSON at line 1"),
        ("c.json", None, "{broken", None),  # a new JSON file may be a broken fixture
        ("p.toml", 'a = "b"\n', "a = \n", "invalid TOML"),
        ("r.txt", "a", "(", None),
    ],
)
def test_syntax_note(tmp_path, name, before, after, broken):
    note = syntax_note(tmp_path / name, before, after, name)
    if broken is None:
        assert note == ""
    else:
        assert note.startswith(f"\n[KaroX syntax check: {name} no longer parses: {broken}")


def test_syntax_note_on_a_new_file_names_the_python(tmp_path):
    note = syntax_note(tmp_path / "a.py", None, "x = [\n", "a.py")
    assert note.startswith("\n[KaroX syntax check: a.py does not parse (Python 3.")
    assert syntax_note(tmp_path / "b.py", None, "\ufeff# coding: utf-8\nx = 1\n", "b.py") == ""


def test_edit_and_write_report_a_broken_file(ctx):
    path = ctx.workspace / "m.py"
    path.write_text("def f():\n    return 1\n", encoding="utf-8")
    ctx.files.record_read(path)
    args = {"file_path": "m.py", "old_string": "return 1", "new_string": "return (1"}
    quiet = asyncio.run(EditTool().run(args, ctx))
    assert "syntax check" not in quiet.content  # off by default
    path.write_text("def f():\n    return 1\n", encoding="utf-8")
    ctx.files.record_read(path)
    ctx.syntax_check = True
    loud = asyncio.run(EditTool().run(args, ctx))
    assert "[KaroX syntax check: m.py no longer parses: SyntaxError at line 2" in loud.content
    ok = asyncio.run(
        WriteTool().run({"file_path": "n.py", "content": "def g():\n    return 2\n"}, ctx)
    )
    assert "syntax check" not in ok.content
    bad = asyncio.run(WriteTool().run({"file_path": "o.py", "content": "def g(:\n"}, ctx))
    assert "[KaroX syntax check: o.py does not parse" in bad.content
