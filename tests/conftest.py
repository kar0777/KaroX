import threading

import pytest
from tests.finalcheck_kit import repo  # noqa: F401

from karox6.cli_interrupts import let_commands_be_interrupted
from karox6.tools.base import ToolContext
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell

let_commands_be_interrupted()  # a suite started in the background: its commands still stop


@pytest.fixture
def ctx(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ToolContext(
        workspace=ws,
        session_dir=tmp_path / "session",
        files=FileTracker(ws),
        jobs=JobManager(),
        shell=detect_shell(),
    )


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    """No test reads the user's real ~/.karox6 (config, saved API key)."""
    home = tmp_path_factory.mktemp("karox_home")
    monkeypatch.setenv("KAROX_HOME", str(home))
    monkeypatch.setenv("KAROX_MODEL_CATALOG", "0")  # no test downloads models.dev
    monkeypatch.setenv("KAROX_SKILLS", "0")  # the user's own skills stay out of tests
    monkeypatch.setenv("KAROX_HOOKS", "0")  # and so do their hooks
    monkeypatch.setenv("KAROX_BROWSER", "0")  # the same tool set on every machine
    monkeypatch.setenv("KAROX_DESKTOP", "0")
    monkeypatch.setenv("KAROX_LOCAL_SERVERS", "0")  # the same setup list on every machine
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    # a chat that quits during an update refuses every later one: not in the next test
    monkeypatch.setattr("karox6.update_process._ABORT", threading.Event())
