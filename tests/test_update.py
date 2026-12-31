"""`karox update` on a temporary git repository and a temporary venv (no network)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.update_kit import (
    ENTRY_POINTS,
    commit,
    git,
    offline,  # noqa: F401
    project,  # noqa: F401
)

from karox6 import update, update_install, update_process, update_version

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def test_versions_sort_as_pep_440() -> None:
    ordered = [
        "0",
        "6.0.0.dev9",
        "6.0.0.dev34",
        "6.0.0.dev40",
        "6.0.0a1",
        "6.0.0b1",
        "6.0.0rc2",
        "6.0.0",
    ]
    ordered += ["6.0.0.post1", "6.0.1", "6.1"]
    keys = [update_version.version_key(v) for v in ordered]
    assert keys == sorted(keys)
    assert update_version.newer("6.0.0.dev40", "6.0.0.dev34")
    assert update_version.newer("6.0.0b1", "6.0.0.dev79")
    assert not update_version.newer("6.0.0.dev34", "6.0.0.dev34")
    assert update_version.version_key("6.0") == update_version.version_key("6.0.0")


def test_update_installs_lists_changes_and_keeps_a_working_install_on_failure(
    project: tuple[Path, str], tmp_path: Path
) -> None:
    repo, python = project
    source = update.Source(repo=str(repo), branch="karox6/main")
    lines: list[str] = []

    # 1. Nothing installed yet: the first update builds and installs 1.0.dev1.
    first = update.run_update(source, lines.append, python=python, workdir=tmp_path)
    assert first.status == "updated"
    now = update_version.installed(python, ask=True)
    assert now.version == "1.0.dev1"
    assert now.commit == first.new_commit
    assert now.branch == "karox6/main"
    assert any(line.startswith("building KaroX 1.0.dev1") for line in lines)

    # 2. Again: up to date, nothing is built.
    lines.clear()
    again = update.run_update(source, lines.append, python=python, workdir=tmp_path)
    assert again.status == "current"
    assert not any("building" in line for line in lines)
    assert update.describe(again) == [f"KaroX 1.0.dev1 ({first.new_commit[:7]}) is up to date."]

    # 3. Two new commits and a new version: listed, newest first, then installed.
    commit(repo, "feat: a thing")
    (repo / "entry_points.txt").write_text(ENTRY_POINTS, encoding="utf-8")
    head = commit(repo, "chore: 1.0.dev2", version="1.0.dev2")
    check = update.run_update(source, lines.append, python=python, check_only=True)
    assert check.status == "available"
    assert [c.split(" ", 1)[1] for c in check.changes] == ["chore: 1.0.dev2", "feat: a thing"]
    assert (
        update_version.installed(python, ask=True).version == "1.0.dev1"
    )  # a check changes nothing
    done = update.run_update(source, lines.append, python=python, workdir=tmp_path)
    assert done.status == "updated"
    text = "\n".join(update.describe(done))
    assert f"updated: 1.0.dev1 ({first.new_commit[:7]}) -> 1.0.dev2 ({head[:7]})" in text
    assert "feat: a thing" in text
    assert update_version.installed(python, ask=True).version == "1.0.dev2"
    suffix = ".exe" if sys.platform == "win32" else ""
    scripts = Path(python).parent
    assert (scripts / f"karox{suffix}").is_file()
    assert not (scripts / f"karox6{suffix}").exists()

    # 4. A build that does not start is refused before the installation is touched.
    commit(repo, "broken", version="1.0.dev3", cli="def main(:\n")
    with pytest.raises(update_process.UpdateError, match="does not start"):
        update.run_update(source, lines.append, python=python, workdir=tmp_path)
    assert update_version.installed(python, ask=True).version == "1.0.dev2"
    commit(repo, "fixed", version="1.0.dev4")

    # 5. A missing branch is a sentence, not a traceback.
    with pytest.raises(update_process.UpdateError, match="cannot fetch nope"):
        update.run_update(update.Source(str(repo), "nope"), lines.append, python=python)
    assert not list(tmp_path.glob("karox6-update-*"))  # temporary clones are removed


@pytest.mark.skipif(sys.platform != "win32", reason="a running .exe is locked only on Windows")
def test_update_replaces_a_running_launcher_on_windows(
    project: tuple[Path, str], tmp_path: Path
) -> None:
    repo, python = project
    source = update.Source(repo=str(repo), branch="karox6/main")
    update.run_update(source, lambda _l: None, python=python, force=True, workdir=tmp_path)
    exe = Path(python).parent / "karox.exe"
    assert exe.is_file()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    running = subprocess.Popen(
        [str(exe), "sleep", "60"],
        stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        env=env,
    )
    try:
        assert running.stdout is not None
        assert running.stdout.readline().strip() == "sleeping"
        with pytest.raises(PermissionError):
            exe.unlink()  # what pip would trip over
        version = f"1.0.dev{int(time.time())}"
        commit(repo, "while running", version=version)
        result = update.run_update(source, lambda _l: None, python=python, workdir=tmp_path)
        assert result.status == "updated"
        assert update_version.installed(python, ask=True).version == version
        out = subprocess.run([str(exe)], capture_output=True, text=True, check=True, env=env).stdout
        assert out.strip() == f"karox {version}"  # the new launcher works
        assert list(exe.parent.glob("karox.exe.*.old"))  # the running one, moved aside
    finally:
        running.kill()
        running.wait()
    update_install.cleanup_old_launchers(python)  # a later start removes it
    assert not list(exe.parent.glob("karox.exe.*.old"))


def test_background_check_asks_once_a_day_and_never_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        update_version, "installed", lambda *a, **k: update_version.Installed("6.0.0.dev40")
    )
    asked: list[str] = []

    def fetch(source: update.Source) -> tuple[str, str]:
        asked.append(source.branch)
        return "6.0.0.dev41", "a" * 40

    source = update.Source("https://example.test/r.git", "karox6/main")
    assert update.check_cached(tmp_path, source, now=1000.0, fetch=fetch) == "6.0.0.dev41"
    assert update.check_cached(tmp_path, source, now=2000.0, fetch=fetch) == "6.0.0.dev41"
    assert asked == ["karox6/main"]  # the second answer came from the saved state
    state = json.loads((tmp_path / update.STATE_FILE).read_text(encoding="utf-8"))
    assert state["version"] == "6.0.0.dev41"

    def boom(_source: update.Source) -> tuple[str, str]:
        raise OSError("offline")

    later = 1000.0 + update.CHECK_EVERY_S + 1
    assert update.check_cached(tmp_path, source, now=later, fetch=boom) is None
    older = lambda _s: ("6.0.0.dev39", "b" * 40)  # noqa: E731
    assert update.check_cached(tmp_path, source, now=later * 2, fetch=older) is None


def test_the_check_stays_off_in_a_source_tree() -> None:
    assert update_version.from_checkout()  # the tests run KaroX from src/


def test_install_script_quotes_repo_and_branch(project: tuple[Path, str], tmp_path: Path) -> None:
    """A repo path or branch with a ' used to write invalid Python into _build.py
    (r'...' raw strings) — the installed karox6 could not even start."""
    repo, _python = project
    quoted = tmp_path / "we 're" / "repo"
    quoted.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(quoted)], check=True)
    git(quoted, "branch", "it's/main")
    root = Path(__file__).resolve().parents[1] / "scripts"
    venv = tmp_path / "venv"
    if sys.platform == "win32":
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if shell is None:
            pytest.skip("no PowerShell")
        argv = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        argv += [str(root / "install_latest.ps1"), "-Venv", str(venv), "-Repo", str(quoted)]
        argv += ["-Branch", "it's/main", "-Python", sys.executable]
    else:
        argv = ["sh", str(root / "install_latest.sh"), "--venv", str(venv), "--repo", str(quoted)]
        argv += ["--branch", "it's/main", "--python", sys.executable]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    run = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=600,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    # _build.py inside the installed wheel must be valid Python quoting the values.
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    python = scripts / ("python.exe" if sys.platform == "win32" else "python")
    probe = subprocess.run(
        [str(python), "-c", "import karox6._build as b; print(repr(b.REPO), repr(b.BRANCH))"],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    assert probe.stdout.strip() == repr(str(quoted)) + " " + repr("it's/main")


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_update_uses_uv_in_an_environment_without_pip(
    project: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`uv tool install karox6` makes a venv without pip: the update builds and installs
    with uv instead."""
    repo, _python = project
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_NO_CACHE", "1")
    venv = tmp_path / "nopip"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    python = str(scripts / ("python.exe" if sys.platform == "win32" else "python"))
    source = update.Source(repo=str(repo), branch="karox6/main")
    result = update.run_update(source, lambda _l: None, python=python, workdir=tmp_path)
    assert result.status == "updated"
    assert update_version.installed(python, ask=True).version == result.new_version


def test_a_login_in_the_repository_address_is_not_shown_or_kept(tmp_path):
    secret = update.Source("https://me:s3cret@git.example.com/k.git", "main")
    assert secret.shown == "https://git.example.com/k.git"
    assert update.Source("git@github.com:a/b.git").shown == "git@github.com:a/b.git"
    update.check_cached(tmp_path, secret, fetch=lambda _source: ("1.0", "abc"))
    assert "s3cret" not in (tmp_path / update.STATE_FILE).read_text(encoding="utf-8")
    token = update.Source("https://git.example.com/k.git?access_token=s3cret#x")
    assert token.shown == "https://git.example.com/k.git"
    failed = subprocess.CompletedProcess([], 1, "", f"fatal: unable to access '{secret.repo}'")
    assert "s3cret" not in update_process.tail(failed)
