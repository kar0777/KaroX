"""Tests for the finish gate and no-progress wrap-up guard."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from karox6 import cli
from karox6.core import events as ev
from karox6.core import loopguard
from karox6.core.loopguard import (
    NO_PROGRESS_NOTICE,
    WorkspaceMonitor,
)
from karox6.core.messages import Usage
from karox6.core.session import Session, SessionConfig
from karox6.providers.scripted import ScriptedProvider, Turn
from karox6.settings import load_settings
from karox6.tools.base import ToolResult
from karox6.tools.files import FileTracker

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(ws: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=ws, check=True, capture_output=True, stdin=subprocess.DEVNULL
    )


def make_repo(tmp_path: Path, files: dict[str, str] | None = None, *, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir()
    git(ws, "init", "-q")
    git(ws, "config", "user.email", "t@example.com")
    git(ws, "config", "user.name", "t")
    initial = files or {"app.py": "def f():\n    return 1\n", "tests/test_app.py": "assert True\n"}
    for rel, content in initial.items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "init")
    return ws


def run(session: Session, prompt: str = "task") -> list[ev.Event]:
    async def collect() -> list[ev.Event]:
        return [e async for e in session.run(prompt)]

    return asyncio.run(collect())


def finished(events: list[ev.Event]) -> ev.RunFinished:
    assert isinstance(events[-1], ev.RunFinished)
    return events[-1]


# -- git edge cases: no HEAD, failure, timeout, submodules, home/backslash ignore ---------


@needs_git
def test_git_failure_keeps_previous_hash_and_timeout_disables_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = make_repo(tmp_path)

    # 1. Transient failure (returns None / rc=128) keeps previous hash and stays in git mode.
    real_run_git = loopguard._run_git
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

    monkeypatch.setattr(loopguard, "_run_git", flaky_git)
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

    monkeypatch.setattr(loopguard, "_run_git", timeout_on_second)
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


# -- progress guard -----------------------------------------------------------------------


@needs_git
def test_progress_guard_fires_once_after_step_12_and_not_before(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    # 11 tool steps + finish: must NOT fire before step 12.
    short_turns = [Turn(calls=[("glob", {"pattern": f"x{i}*"})]) for i in range(11)] + [
        Turn(text="done")
    ]
    short_provider = ScriptedProvider(short_turns)
    short_cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "h1")
    short_events = run(Session(short_cfg, short_provider))
    assert not [e for e in short_events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]

    # 15 tool steps + finish: fires once right after step 12 (visible on step 13 request).
    long_turns = [Turn(calls=[("glob", {"pattern": f"y{i}*"})]) for i in range(15)] + [
        Turn(text="done")
    ]
    long_provider = ScriptedProvider(long_turns)
    long_cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "h2")
    long_events = run(Session(long_cfg, long_provider))
    notices = [e for e in long_events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(notices) == 1
    assert notices[0].text == NO_PROGRESS_NOTICE
    assert all(
        NO_PROGRESS_NOTICE not in m.content
        for req in long_provider.requests[:12]
        for m in req.messages
    )
    assert long_provider.requests[12].messages[-1].content == NO_PROGRESS_NOTICE
    assert all(req.max_output_tokens is None for req in long_provider.requests)


@needs_git
def test_progress_guard_counts_new_shell_commands_as_progress(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    # 15 distinct read-only shell commands: exploration through the shell is progress.
    new_turns = [Turn(calls=[("bash", {"command": f"echo explore {i}"})]) for i in range(15)] + [
        Turn(text="done")
    ]
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "h1")
    events = run(Session(cfg, ScriptedProvider(new_turns)))
    assert not [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]

    # Commands differing only in whitespace are the same command: not progress.
    same = [
        Turn(calls=[("bash", {"command": "echo" + " " * (i + 1) + "same"})]) for i in range(15)
    ] + [Turn(text="done")]
    cfg2 = SessionConfig(model="m", workspace=ws, home=tmp_path / "h2")
    events2 = run(Session(cfg2, ScriptedProvider(same)))
    assert len([e for e in events2 if isinstance(e, ev.Notice) and e.kind == "progress_guard"]) == 1


@needs_git
def test_progress_guard_failed_shell_commands_do_not_count_as_progress(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    turns = [
        Turn(calls=[("bash", {"command": f"echo failing probe {i}; exit 1"})]) for i in range(15)
    ] + [Turn(text="done")]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home")
    events = run(Session(cfg, provider))
    notices = [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(notices) == 1


@needs_git
def test_progress_guard_resets_on_diff_change(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    turns = [
        *[Turn(calls=[("glob", {"pattern": f"a{i}*"})]) for i in range(9)],
        # Step 10 edits app.py -> diff changes -> resets streak to 0.
        Turn(
            calls=[
                (
                    "edit",
                    {"file_path": "app.py", "old_string": "return 1", "new_string": "return 2"},
                )
            ]
        ),
        # Steps 11..19 (9 steps without diff change): still < 10 -> must NOT fire yet.
        *[Turn(calls=[("glob", {"pattern": f"b{i}*"})]) for i in range(9)],
        # Step 20 (10th consecutive no-progress step): fires once!
        Turn(calls=[("glob", {"pattern": "c0*"})]),
        Turn(text="done"),
    ]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home")
    events = run(Session(cfg, provider))
    notices = [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(notices) == 1
    assert all(
        NO_PROGRESS_NOTICE not in m.content for req in provider.requests[:20] for m in req.messages
    )
    assert provider.requests[20].messages[-1].content == NO_PROGRESS_NOTICE


@needs_git
def test_progress_guard_resets_stall_on_first_time_read_only(tmp_path: Path) -> None:
    files = {f"f{i}.txt": f"line {i}\n" for i in range(5)}
    ws = make_repo(tmp_path, files=files)
    turns = [
        *[Turn(calls=[("glob", {"pattern": f"g{i}*"})]) for i in range(9)],
        # Step 10 reads f0.txt for the FIRST time -> resets no-progress streak.
        Turn(calls=[("read", {"file_path": "f0.txt"})]),
        # Steps 11..12 re-read f0.txt and run glob -> streak is only 2 (< 10), no notice!
        Turn(calls=[("read", {"file_path": "f0.txt"})]),
        Turn(calls=[("glob", {"pattern": "g99*"})]),
        Turn(text="done"),
    ]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home")
    events = run(Session(cfg, provider))
    assert not [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]


@needs_git
def test_progress_guard_token_trigger_requires_step_12_and_resets_on_diff(
    tmp_path: Path,
) -> None:
    ws = make_repo(tmp_path)
    big = Usage(input_tokens=1000, output_tokens=10_000, requests=1)

    # 1. A high-token stall BEFORE step 12 (11 steps, 110k output tokens, no first-time
    # reads, new shell commands or diff changes): the token trigger respects the step minimum.
    early_turns = [
        *[Turn(calls=[("glob", {"pattern": f"early{i}*"})], usage=big) for i in range(11)],
        Turn(text="done"),
    ]
    p_early = ScriptedProvider(early_turns)
    e_early = run(
        Session(
            SessionConfig(model="m", workspace=ws, home=tmp_path / "h1"),
            p_early,
        )
    )
    assert not [e for e in e_early if isinstance(e, ev.Notice) and e.kind == "progress_guard"]

    # 2. The same stall reaching step 12 (>60k tokens, >=8 no-progress/no-diff steps):
    # fires once right after step 12 (visible on request 12, i.e., step 13).
    step12_turns = [
        *[Turn(calls=[("glob", {"pattern": f"stall{i}*"})], usage=big) for i in range(13)],
        Turn(text="done"),
    ]
    p_step12 = ScriptedProvider(step12_turns)
    e_step12 = run(
        Session(
            SessionConfig(model="m", workspace=ws, home=tmp_path / "h2"),
            p_step12,
        )
    )
    notices = [e for e in e_step12 if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(notices) == 1
    assert all(
        NO_PROGRESS_NOTICE not in m.content for req in p_step12.requests[:12] for m in req.messages
    )
    assert p_step12.requests[12].messages[-1].content == NO_PROGRESS_NOTICE

    # 3. Output tokens count since the last diff change: reaching 60k on the diff-changing
    # step at step 6, then only 40k across 8 no-progress/no-diff steps (7..14), must NOT trigger.
    small = Usage(input_tokens=1000, output_tokens=5_000, requests=1)
    reset_turns: list[Any] = [
        *[Turn(calls=[("glob", {"pattern": f"pre{i}*"})], usage=big) for i in range(5)],
        Turn(
            calls=[
                (
                    "edit",
                    {"file_path": "app.py", "old_string": "return 1", "new_string": "return 2"},
                )
            ],
            usage=big,
        ),  # step 6: 60k total, diff changed -> token count since diff resets to 0
        *[
            Turn(calls=[("glob", {"pattern": f"post{i}*"})], usage=small) for i in range(8)
        ],  # steps 7..14: 8 no-progress/no-diff steps, 40k since diff (<= 60k) -> no fire
        Turn(text="done"),
    ]
    p_reset = ScriptedProvider(reset_turns)
    e_reset = run(
        Session(
            SessionConfig(model="m", workspace=ws, home=tmp_path / "h3"),
            p_reset,
        )
    )
    assert not [e for e in e_reset if isinstance(e, ev.Notice) and e.kind == "progress_guard"]


@needs_git
def test_progress_guard_token_trigger_fires_at_no_progress_step_8(tmp_path: Path) -> None:
    files = {f"f{i:02d}.txt": f"line {i}\n" for i in range(4)}
    ws = make_repo(tmp_path, files=files)
    big = Usage(input_tokens=1000, output_tokens=10_000, requests=1)
    turns: list[Any] = [
        *[Turn(calls=[("read", {"file_path": f"f{i:02d}.txt"})], usage=big) for i in range(4)],
        *[Turn(calls=[("glob", {"pattern": f"stall{i}*"})], usage=big) for i in range(8)],
        Turn(text="done"),
    ]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home")
    events = run(Session(cfg, provider))
    notices = [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(notices) == 1
    assert all(
        NO_PROGRESS_NOTICE not in m.content for req in provider.requests[:12] for m in req.messages
    )
    assert provider.requests[12].messages[-1].content == NO_PROGRESS_NOTICE


def test_no_progress_notice_does_not_push_an_edit() -> None:
    text = NO_PROGRESS_NOTICE.lower()
    assert "stop exploring" in text
    assert "best conclusion" in text
    assert "make a change only if the user's task asks for changes" in text
    assert "read-only or analysis task" in text
    assert "verification" in text
    assert "what is resolved and what remains unresolved" in text
    assert "make the minimal change" not in text


def test_progress_guard_over_tokens_fires_once_for_a_real_stall() -> None:
    # Keep the ordinary stall branch out of the way: this exercises the token branch itself.
    guard = loopguard.ProgressGuard(stall_steps=99)
    guard.reset("same-hash")
    notices = [guard.observe(step, "same-hash", 0, step * 10_000) for step in range(1, 15)]
    assert notices[:11] == [None] * 11
    assert notices[11] == NO_PROGRESS_NOTICE
    assert notices[12:] == [None] * 2


def test_progress_guard_token_ceiling_fires_while_exploration_continues() -> None:
    guard = loopguard.ProgressGuard(token_threshold=100, stall_steps=99)
    guard.reset("same-hash")
    notices = []
    for step in range(1, 6):
        guard.note_command(f"echo probe {step}")
        notices.append(guard.observe(step, "same-hash", step, step * 100))
    assert notices[:4] == [None] * 4
    assert notices[4] == NO_PROGRESS_NOTICE


def test_progress_guard_token_ceiling_counts_tokens_since_the_last_diff() -> None:
    guard = loopguard.ProgressGuard(token_threshold=100, stall_steps=99)
    guard.reset("start-hash")
    assert guard.observe(1, "start-hash", 0, 350) is None
    assert guard.observe(2, "changed-hash", 0, 450) is None
    assert guard.observe(3, "changed-hash", 1, 800) is None
    assert guard.observe(4, "changed-hash", 2, 850) is None
    assert guard.observe(5, "changed-hash", 3, 851) == NO_PROGRESS_NOTICE


def test_progress_guard_failed_command_does_not_use_up_its_first_success() -> None:
    guard = loopguard.ProgressGuard(min_step=1, stall_steps=2)
    guard.reset("same-hash")
    guard.note_command("echo probe", success=False)
    assert guard.observe(1, "same-hash", 0, 0) is None
    guard.note_command("echo probe", success=True)
    assert guard.observe(2, "same-hash", 0, 0) is None


@needs_git
def test_progress_guard_token_trigger_ignores_active_read_only_exploration(tmp_path: Path) -> None:
    files = {f"f{i:02d}.txt": f"line {i}\n" for i in range(8)}
    ws = make_repo(tmp_path, files=files)
    big = Usage(input_tokens=1000, output_tokens=10_000, requests=1)
    turns: list[Any] = []
    for i in range(16):
        if i % 2 == 0:
            calls = [("read", {"file_path": f"f{i // 2:02d}.txt"})]
        else:
            calls = [("bash", {"command": f"echo audit {i}"})]
        turns.append(Turn(calls=calls, usage=big))
    turns.append(Turn(text="done"))

    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home")
    events = run(Session(cfg, provider))
    assert finished(events).status == "completed"
    assert not [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]


@needs_git
def test_progress_guard_token_ceiling_fires_during_continued_exploration(tmp_path: Path) -> None:
    files = {f"f{i:02d}.txt": f"line {i}\n" for i in range(15)}
    ws = make_repo(tmp_path, files=files)
    big = Usage(input_tokens=1000, output_tokens=10_000, requests=1)
    turns: list[Any] = []
    for i in range(30):
        if i % 2 == 0:
            calls = [("read", {"file_path": f"f{i // 2:02d}.txt"})]
        else:
            calls = [("bash", {"command": f"echo audit {i}"})]
        turns.append(Turn(calls=calls, usage=big))
    turns.append(Turn(text="done"))

    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home")
    events = run(Session(cfg, provider))
    notices = [e for e in events if isinstance(e, ev.Notice) and e.kind == "progress_guard"]
    assert len(notices) == 1
    assert all(
        NO_PROGRESS_NOTICE not in m.content for req in provider.requests[:20] for m in req.messages
    )
    assert any(req.messages[-1].content == NO_PROGRESS_NOTICE for req in provider.requests[20:])


@needs_git
def test_progress_guard_flag_off_matches_old_behaviour(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    turns = [Turn(calls=[("glob", {"pattern": f"z{i}*"})]) for i in range(15)] + [Turn(text="done")]
    provider = ScriptedProvider(turns)
    cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / "home", progress_guard=False)
    events = run(Session(cfg, provider))
    assert finished(events).status == "completed"
    assert not [e for e in events if isinstance(e, ev.Notice)]


# -- CLI and config flags -----------------------------------------------------------------


def test_flags_defaults_and_cli_config_switchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))
    default_cfg = SessionConfig(model="m")
    assert default_cfg.progress_guard is True

    args = cli._parser().parse_args(["run", "--model", "m", "task"])
    cfg = cli._session_config(args, tmp_path, tmp_path / "home", stream_deltas=False)
    assert cfg.progress_guard is True

    # a CLI flag turns it off
    args_toggled = cli._parser().parse_args(["run", "--model", "m", "--no-progress-guard", "task"])
    cfg_toggled = cli._session_config(
        args_toggled, tmp_path, tmp_path / "home", stream_deltas=False
    )
    assert cfg_toggled.progress_guard is False

    # config.toml turns it off, and a CLI flag can turn it back on; a retired setting is skipped
    (tmp_path / "config.toml").write_text(
        "finish_gate = true\nprogress_guard = false\n", encoding="utf-8"
    )
    settings = load_settings()
    assert settings == {"progress_guard": False}
    args_cfg = cli._parser(settings).parse_args(["run", "--model", "m", "task"])
    assert args_cfg.progress_guard is False
    args_override = cli._parser(settings).parse_args(
        ["run", "--model", "m", "--progress-guard", "task"]
    )
    assert args_override.progress_guard is True


# -- commit tracking (HEAD movement during run) -------------------------------------------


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
        files={
            "app.py": "x = 1\n",
            "dirty.py": "d = 1\n",
            "tests/test_app.py": "assert True\n",
        },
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


class _FakePageTool:
    description = "page"
    parameters: dict[str, object] = {"type": "object"}
    read_only = False

    def __init__(self, name: str) -> None:
        self.name = name

    async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
        return ToolResult("Result: ok")


@needs_git
@pytest.mark.parametrize("name", ["browser", "page_screenshot"])
def test_progress_guard_counts_new_page_checks_as_progress(tmp_path: Path, name: str) -> None:
    ws = make_repo(tmp_path)

    def notices(home: str, calls: list[dict[str, object]]) -> int:
        turns = [Turn(calls=[(name, args)]) for args in calls] + [Turn(text="done")]
        cfg = SessionConfig(model="m", workspace=ws, home=tmp_path / home)
        events = run(Session(cfg, ScriptedProvider(turns), extra_tools=[_FakePageTool(name)]))
        return sum(isinstance(e, ev.Notice) and e.kind == "progress_guard" for e in events)

    # Testing the finished page step by step is work; asking for the same thing again is not.
    assert notices("h1", [{"action": "js", "code": f"check({i})"} for i in range(15)]) == 0
    same = [{"action": "js", "code": f"check({i % 2})"} for i in range(15)]
    assert notices("h2", same) == 1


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
