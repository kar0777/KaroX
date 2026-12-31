"""The guard against runs that make no progress."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.guards_kit import finished, make_repo, needs_git, run
from tests.scripted import ScriptedProvider, Turn

from karox6.core import events as ev
from karox6.core import loopguard
from karox6.core.config import SessionConfig
from karox6.core.loopguard import NO_PROGRESS_NOTICE
from karox6.core.messages import Usage
from karox6.core.session import Session
from karox6.tools.base import ToolResult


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
def test_progress_guard_token_trigger_requires_step_12_and_resets_on_diff(tmp_path: Path) -> None:
    ws = make_repo(tmp_path)
    big = Usage(input_tokens=1000, output_tokens=10_000, requests=1)

    # 1. A high-token stall BEFORE step 12 (11 steps, 110k output tokens, no first-time
    # reads, new shell commands or diff changes): the token trigger respects the step minimum.
    early_turns = [
        *[Turn(calls=[("glob", {"pattern": f"early{i}*"})], usage=big) for i in range(11)],
        Turn(text="done"),
    ]
    p_early = ScriptedProvider(early_turns)
    e_early = run(Session(SessionConfig(model="m", workspace=ws, home=tmp_path / "h1"), p_early))
    assert not [e for e in e_early if isinstance(e, ev.Notice) and e.kind == "progress_guard"]

    # 2. The same stall reaching step 12 (>60k tokens, >=8 no-progress/no-diff steps):
    # fires once right after step 12 (visible on request 12, i.e., step 13).
    step12_turns = [
        *[Turn(calls=[("glob", {"pattern": f"stall{i}*"})], usage=big) for i in range(13)],
        Turn(text="done"),
    ]
    p_step12 = ScriptedProvider(step12_turns)
    e_step12 = run(Session(SessionConfig(model="m", workspace=ws, home=tmp_path / "h2"), p_step12))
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
    e_reset = run(Session(SessionConfig(model="m", workspace=ws, home=tmp_path / "h3"), p_reset))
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
