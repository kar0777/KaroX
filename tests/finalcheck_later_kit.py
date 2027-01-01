"""For the tests of a final check that goes on after the answer."""

import pytest
from tests.finalcheck_kit import PY, git
from tests.fullscreen_kit import make_full_app
from tests.scripted import Turn

from karox6.tools.finalcheck import later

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
        tmp_path, turns, ui, config_kwargs={"final_check": True, "chat": True}, snapshots=True
    )
