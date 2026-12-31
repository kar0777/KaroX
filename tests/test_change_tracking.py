"""Which files of a repository a run changed."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from tests.guards_kit import finished, git, make_repo, needs_git, run
from tests.scripted import ScriptedProvider, Turn

from karox6 import cli_args, cli_session
from karox6.core import events as ev
from karox6.core import workspace_state
from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.core.workspace_state import WorkspaceMonitor
from karox6.settings import load_settings
from karox6.tools.files import FileTracker


@needs_git
def test_git_failure_keeps_previous_hash_and_timeout_disables_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_repo(tmp_path)

    # 1. Transient failure (returns None / rc=128) keeps previous hash and stays in git mode.
    real_run_git = workspace_state._run_git
    calls = 0

    def flaky_git(
        workspace: Path, *args: str, timeout: float = 20.0
    ) -> subprocess.CompletedProcess[bytes] | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_run_git(workspace, *args, timeout=timeout)
        if calls == 2:
            return None
        return subprocess.CompletedProcess(["git", *args], 128, b"", b"transient error")

    monkeypatch.setattr(workspace_state, "_run_git", flaky_git)
    monitor = WorkspaceMonitor(ws)
    start_hash = monitor.initialize()
    assert monitor.in_git is True
    assert monitor.disabled is False
    # Transient failures must NOT switch to nogit or alter the hash.
    assert monitor.diff_hash() == start_hash
    assert monitor.diff_hash() == start_hash
    assert monitor.in_git is True
    assert monitor.disabled is False

    # 2. Timeout disables the guard for the rest of the run (no more git calls after timeout).
    timeout_calls = 0

    def timeout_on_second(
        workspace: Path, *args: str, timeout: float = 20.0
    ) -> subprocess.CompletedProcess[bytes] | None:
        nonlocal timeout_calls
        timeout_calls += 1
        if timeout_calls == 1:
            return real_run_git(workspace, *args, timeout=timeout)
        raise subprocess.TimeoutExpired(["git", *args], timeout)

    monkeypatch.setattr(workspace_state, "_run_git", timeout_on_second)
    turns = [Turn(calls=[("glob", {"pattern": f"t{i}*"})]) for i in range(14)] + [Turn(text="done")]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home_to")
    events = run(Session(cfg, provider))
    assert finished(events).status == "completed"
    # Call 1 at initialize(), calls 2 and 3 time out on step 1: disabled, no call after
    assert timeout_calls == 3
    assert not [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]


@needs_git
def test_submodule_edits_update_hash_and_count_as_changes(tmp_path: Path) -> None:
    sub_src = make_repo(
        tmp_path, files={"lib.py": "val = 1\n", "tests/test_lib.py": "assert True\n"}, name="subsrc"
    )
    ws = make_repo(tmp_path, files={"app.py": "x = 1\n"}, name="main")
    git(ws, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "sub")
    git(ws, "commit", "-qm", "add submodule")

    # Repeated edits inside the submodule must change the workspace hash each time (no false stall).
    monitor = WorkspaceMonitor(ws)
    h0 = monitor.initialize()
    (ws / "sub" / "lib.py").write_text("val = 2\n", encoding="utf-8")
    h1 = monitor.diff_hash()
    assert h1 != h0
    (ws / "sub" / "lib.py").write_text("val = 3\n", encoding="utf-8")
    h2 = monitor.diff_hash()
    assert h2 != h1


@needs_git
def test_home_inside_workspace_and_backslash_ignore_entries(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    home = ws / ".karox" / "home"
    # With KaroX home inside the workspace, session.jsonl writes every step must NOT count as
    # workspace progress (progress guard still fires at step 12).
    turns = [Turn(calls=[("glob", {"pattern": f"k{i}*"})]) for i in range(13)] + [Turn(text="done")]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=home)
    events = run(Session(cfg, provider))
    assert finished(events).final_text == "done"
    pg_notices = [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(pg_notices) == 1

    # Explicit backslash ignore entries are normalized on both sides.
    monitor = WorkspaceMonitor(ws, ignore=(r".karox\home",))
    h0 = monitor.initialize()
    (home / "extra.log").write_text("more data\n", encoding="utf-8")
    assert monitor.diff_hash() == h0

    tracker = FileTracker(ws, ignore=(r".karox\home",))
    tracker.record_write(home / "extra.log")
    assert tracker.changed_files() == []


@needs_git
def test_a_workspace_inside_a_repository_knows_its_files(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, files={"pkg/app/main.py": "x = 1\n", "lib/util.py": "y = 1\n"})
    ws = repo / "pkg" / "app"
    monitor = WorkspaceMonitor(ws, ignore=(".karox",))
    tracker = FileTracker(ws, ignore=(".karox",))
    seen = [monitor.initialize()]
    for text in ("x = 22\n", "x = 333\n"):  # the same file again is progress too
        (ws / "main.py").write_text(text, encoding="utf-8")
        tracker.record_write(ws / "main.py")
        seen.append(monitor.diff_hash())
    assert len(set(seen)) == 3
    (ws / ".karox").mkdir()
    (ws / ".karox" / "session.jsonl").write_text("{}", encoding="utf-8")
    assert monitor.diff_hash() == seen[-1]
    assert tracker.changed_files() == ["main.py"]  # as the workspace names it, and once
    (repo / "lib" / "util.py").write_text("y = 2\n", encoding="utf-8")
    outside = (repo / "lib" / "util.py").as_posix()
    assert sorted(tracker.changed_files()) == sorted([outside, "main.py"])
    git(repo, "commit", "-qam", "both")
    assert sorted(tracker.changed_files()) == sorted([outside, "main.py"])


def test_flags_defaults_and_cli_config_switchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))
    default_cfg = SessionConfig(model="m")
    assert default_cfg.progress_guard is True

    args = cli_args.build_parser().parse_args(["run", "--model", "m", "task"])
    cfg = cli_session.session_config(args, tmp_path, tmp_path / "home", stream_deltas=False)
    assert cfg.progress_guard is True

    # a CLI flag turns it off
    args_toggled = cli_args.build_parser().parse_args(
        ["run", "--model", "m", "--no-progress-guard", "task"]
    )
    cfg_toggled = cli_session.session_config(
        args_toggled, tmp_path, tmp_path / "home", stream_deltas=False
    )
    assert cfg_toggled.progress_guard is False

    # config.toml turns it off, and a CLI flag can turn it back on; a retired setting is skipped
    (tmp_path / "config.toml").write_text(
        "finish_gate = true\nprogress_guard = false\n", encoding="utf-8"
    )
    settings = load_settings()
    assert settings == {"progress_guard": False}
    args_cfg = cli_args.build_parser(settings).parse_args(["run", "--model", "m", "task"])
    assert args_cfg.progress_guard is False
    args_override = cli_args.build_parser(settings).parse_args(
        ["run", "--model", "m", "--progress-guard", "task"]
    )
    assert args_override.progress_guard is True


@needs_git
def test_commit_tracking_edit_and_commit_stays_visible(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    monitor = WorkspaceMonitor(ws)
    h0 = monitor.initialize()
    tracker = FileTracker(ws)

    (ws / "app.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    git(ws, "add", "app.py")
    git(ws, "commit", "-qm", "edit app")

    assert monitor.diff_hash() != h0
    assert tracker.changed_files() == ["app.py"]

    (ws / "tests" / "test_app.py").write_text("assert 1 == 1\n", encoding="utf-8")
    git(ws, "add", "tests/test_app.py")
    git(ws, "commit", "-qm", "edit test")
    assert tracker.changed_files() == ["app.py", "tests/test_app.py"]

    (ws / "tests" / "test_new.py").write_text("assert True\n", encoding="utf-8")
    git(ws, "add", "tests/test_new.py")
    git(ws, "commit", "-qm", "add new test")
    (ws / "tests" / "test_new.py").write_text("assert 2 == 2\n", encoding="utf-8")
    assert tracker.changed_files() == ["app.py", "tests/test_app.py", "tests/test_new.py"]


@needs_git
def test_commit_tracking_dirty_at_start_untouched_stays_excluded(tmp_path: Path) -> None:
    ws = make_repo(
        tmp_path,
        files={"app.py": "x = 1\n", "dirty.py": "d = 1\n", "tests/test_app.py": "assert True\n"},
    )
    # Pre-existing uncommitted edits before session start.
    (ws / "dirty.py").write_text("d = 2\n", encoding="utf-8")
    (ws / "note.txt").write_text("user note\n", encoding="utf-8")

    monitor = WorkspaceMonitor(ws)
    monitor.initialize()
    tracker = FileTracker(ws)

    # Agent edits and commits app.py without touching dirty.py or note.txt.
    (ws / "app.py").write_text("x = 2\n", encoding="utf-8")
    git(ws, "add", "app.py")
    git(ws, "commit", "-qm", "edit app")

    assert tracker.changed_files() == ["app.py"]

    # Once dirty.py is edited again and committed, it becomes visible.
    (ws / "dirty.py").write_text("d = 3\n", encoding="utf-8")
    git(ws, "add", "dirty.py")
    git(ws, "commit", "-qm", "edit dirty")

    assert tracker.changed_files() == ["app.py", "dirty.py"]


@needs_git
def test_commit_tracking_rename_and_delete_after_commit(tmp_path: Path) -> None:
    ws = make_repo(
        tmp_path,
        files={
            "old.py": "def helper():\n    return 42\n",
            "drop.py": "obsolete = True\n",
            "tests/test_old.py": "assert True\n",
        },
    )
    monitor = WorkspaceMonitor(ws)
    monitor.initialize()
    tracker = FileTracker(ws)

    git(ws, "mv", "old.py", "renamed.py")
    git(ws, "rm", "-q", "drop.py")
    git(ws, "rm", "-q", "tests/test_old.py")
    git(ws, "commit", "-qm", "rename and delete")

    expected = ["drop.py", "old.py", "renamed.py", "tests/test_old.py"]
    assert tracker.changed_files() == expected


@needs_git
def test_commit_tracking_repo_with_no_commits_at_start(tmp_path: Path) -> None:
    ws = tmp_path / "unborn"
    ws.mkdir()
    git(ws, "init", "-q")
    git(ws, "config", "user.email", "t@example.com")
    git(ws, "config", "user.name", "t")
    (ws / "pre.txt").write_text("preexisting\n", encoding="utf-8")

    monitor = WorkspaceMonitor(ws)
    h0 = monitor.initialize()
    tracker = FileTracker(ws)
    assert monitor.in_git is True
    assert tracker.changed_files() == []

    (ws / "first.py").write_text("a = 1\n", encoding="utf-8")
    git(ws, "add", "first.py")
    git(ws, "commit", "-qm", "initial commit")

    assert monitor.diff_hash() != h0
    assert tracker.changed_files() == ["first.py"]


def test_commit_tracking_non_git_directory(tmp_path: Path) -> None:
    ws = tmp_path / "plain"
    ws.mkdir()
    tracker = FileTracker(ws)
    monitor = WorkspaceMonitor(ws, fallback_files=tracker.changed_files)
    h0 = monitor.initialize()
    assert monitor.in_git is False
    assert tracker.changed_files() == []

    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    tracker.record_write(ws / "a.py")
    assert tracker.changed_files() == ["a.py"]
    assert monitor.diff_hash() != h0


@needs_git
def test_a_dirty_file_changed_by_a_command_is_reported(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    for name in ("app.py", "notes.txt"):
        (ws / name).write_text("dirty before\n", encoding="utf-8")
    tracker = FileTracker(ws)
    assert tracker.changed_files() == []
    (ws / "app.py").write_text("and changed by a shell command\n", encoding="utf-8")
    assert tracker.changed_files() == ["app.py"]


def test_a_file_dirty_at_the_start_and_then_removed_or_restored_counts(tmp_path: Path) -> None:
    ws = tmp_path
    git(ws, "init", "-q")
    for name in ("a.py", "b.py"):
        (ws / name).write_text("1\n", encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")
    (ws / "a.py").write_text("22\n", encoding="utf-8")
    (ws / "b.py").write_text("33\n", encoding="utf-8")
    (ws / "notes.txt").write_text("n", encoding="utf-8")
    tracker = FileTracker(ws)
    assert tracker.changed_files() == []
    (ws / "notes.txt").unlink()
    git(ws, "checkout", "--", "a.py")
    assert tracker.changed_files() == ["a.py", "notes.txt"]
