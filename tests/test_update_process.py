"""Launchers that are in use, updates that are stopped."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest
from tests.update_kit import (
    git,
    offline,  # noqa: F401
    project,  # noqa: F401
)

from karox6 import update, update_install, update_process, update_version

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def test_install_script_is_idempotent(project: tuple[Path, str], tmp_path: Path) -> None:
    """scripts/install_latest.(ps1|sh): a new venv, then "up to date" on the second run."""
    repo, _python = project
    root = Path(__file__).resolve().parents[1] / "scripts"
    venv = tmp_path / "fresh venv"
    if sys.platform == "win32":
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if shell is None:
            pytest.skip("no PowerShell")
        argv = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        argv += [str(root / "install_latest.ps1"), "-Venv", str(venv), "-Repo", str(repo)]
        argv += ["-Branch", "karox6/main", "-Python", sys.executable]
    else:
        argv = ["sh", str(root / "install_latest.sh"), "--venv", str(venv), "--repo", str(repo)]
        argv += ["--branch", "karox6/main", "--python", sys.executable]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    first = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=600,
        check=False,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    head = git(repo, "rev-parse", "HEAD").strip()
    assert "KaroX: none -> " in first.stdout
    assert f"({head[:7]})" in first.stdout
    second = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=600,
        check=False,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert f"({head[:7]}) is up to date." in second.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="launchers are locked only on Windows")
def test_move_launchers_includes_the_retired_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_install, "_scripts_dir", lambda _python: tmp_path)
    retired = tmp_path / "karox6.exe"
    retired.write_bytes(b"old")
    wheel = tmp_path / "karox6-test.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "karox6-test.dist-info/entry_points.txt", "[console_scripts]\nkarox = karox6.cli:main\n"
        )
    moved = update_install._move_launchers("python", wheel)
    assert retired in moved
    assert moved[retired].read_bytes() == b"old"
    assert not retired.exists()


def test_restore_launchers_replaces_a_partial_exe(tmp_path: Path) -> None:
    """pip can die after writing a new karox.exe: the good .old launcher must come back
    even though an exe exists — the old code skipped the restore then and kept broken."""
    exe = tmp_path / "karox.exe"
    old = tmp_path / "karox.exe.123.old"
    exe.write_bytes(b"partial")
    old.write_bytes(b"good")
    update_install._restore_launchers({exe: old})
    assert exe.read_bytes() == b"good"
    assert not old.exists()


def test_abort_kills_the_update_subprocess_and_unblocks_the_caller() -> None:
    """update_process.abort() is what quitting the TUI calls: a _run stuck in communicate()
    (a 600s clone, a 900s pip) must return at once, and later _runs must refuse."""
    done = threading.Event()

    def stuck() -> None:
        try:
            update_process.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=120)
        finally:
            done.set()

    thread = threading.Thread(target=stuck, daemon=True)
    try:
        update_process._ABORT.clear()
        thread.start()
        deadline = time.monotonic() + 10
        while not update_process._CHILDREN and time.monotonic() < deadline:
            time.sleep(0.02)
        assert update_process._CHILDREN  # the child is registered and running
        update_process.abort()
        assert done.wait(timeout=10)  # communicate() did not wait out the 120s timeout
        with pytest.raises(update_process.UpdateError, match="stopped"):
            update_process.run([sys.executable, "-c", "pass"])
    finally:
        update_process._ABORT.clear()  # never poison the other tests
        thread.join(timeout=10)


def test_describe_and_tail_strip_terminal_controls() -> None:
    """Commit subjects and git/pip stderr are bytes the remote repo wrote: describe()
    and _tail() must not let CSI/OSC reach the terminal."""
    result = update.Result(
        "updated",
        update_version.Installed("1.0", "a" * 40, "karox6/main"),
        "1.1",
        "b" * 40,
        ["abc1234 feat: \x1b[31mred\x1b[0m", "def5678 \x1b]8;;https://evil\x1b\\link"],
    )
    text = "\n".join(update.describe(result))
    assert "\x1b" not in text
    assert "feat: red" in text
    proc = subprocess.CompletedProcess([], 1, "", "\x1b[2Jfatal: nope\x07")
    tail = update_process.tail(proc)
    assert "\x1b" not in tail
    assert "\x07" not in tail
    assert "fatal: nope" in tail


def test_an_abort_before_the_worker_starts_still_stops_it(tmp_path: Path) -> None:
    """/update then /quit at once: close() aborts before the worker thread has called
    run_update, which used to re-arm and run the whole clone and pip anyway."""
    update_process.arm()  # what /update does when it schedules the run
    update_process.abort()  # the quit, before the worker starts
    source = update.Source(repo=str(tmp_path / "no-repo"), branch="karox6/main")
    lines: list[str] = []
    with pytest.raises(update_process.UpdateError, match="stopped"):
        update.run_update(source, lines.append, armed=True, workdir=tmp_path)
    update_process.arm()  # the next update runs again
    with pytest.raises(update_process.UpdateError) as failed:
        update.run_update(source, lines.append, armed=True, workdir=tmp_path)
    assert "stopped" not in str(failed.value)


def test_launchers_come_back_when_the_install_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe, old = tmp_path / "karox.exe", tmp_path / "karox.exe.1-2.old"
    old.write_bytes(b"good")
    monkeypatch.setattr(update_install, "_installer", lambda _python: ([], ["pip"]))
    monkeypatch.setattr(update_install, "_move_launchers", lambda *_: {exe: old})

    def slow(*_args: object, **_kwargs: object) -> None:
        raise update_process.UpdateError("took too long")

    monkeypatch.setattr(update_install, "run", slow)
    with pytest.raises(update_process.UpdateError):
        update_install.install_package("python", tmp_path / "x.whl", [])
    assert exe.read_bytes() == b"good"


@pytest.mark.skipif(sys.platform != "win32", reason="launchers are moved only on Windows")
def test_cleaning_up_leaves_other_programs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_install, "_scripts_dir", lambda _python: tmp_path)
    for name in ("karox.exe.12-34.old", "karox6.exe.1-2.old", "other.exe.backup.old"):
        (tmp_path / name).touch()
    update_install.cleanup_old_launchers("python")
    assert [p.name for p in tmp_path.iterdir()] == ["other.exe.backup.old"]
