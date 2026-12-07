import asyncio
import subprocess

from karox6.core.events import Notice, RunFinished
from karox6.core.review import Finding, verified
from karox6.core.session import Session, SessionConfig
from karox6.providers.scripted import ScriptedProvider, Turn


def git(ws, *args):
    subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)


def repo(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-q")
    git(ws, "config", "user.email", "t@example.com")
    git(ws, "config", "user.name", "t")
    (ws / "base.txt").write_text("base\n", encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "base")
    return ws


def run(session, prompt):
    async def collect():
        return [e async for e in session.run(prompt)]

    return asyncio.run(collect())


CHECK = "echo 'RESULT: 1 (expected 2)'; echo junk > review_tmp.txt"


def test_review_sends_back_only_reproduced_findings_and_cleans_up(tmp_path):
    ws = repo(tmp_path)
    provider = ScriptedProvider(
        [
            Turn(calls=[("write", {"file_path": "f.py", "content": "def f():\n    return 1\n"})]),
            Turn(text="done"),
            # the reviewer (fresh session, same provider)
            Turn(calls=[("bash", {"command": CHECK})]),
            Turn(
                calls=[
                    (
                        "finding",
                        {
                            "requirement": "f() must return 2",
                            "problem": "returns 1",
                            "command": CHECK,
                            "observed": "RESULT: 1 (expected 2)",
                        },
                    ),
                    (
                        "finding",  # never ran: dropped
                        {
                            "requirement": "x",
                            "problem": "y",
                            "command": "python check.py",
                            "observed": "FAILED",
                        },
                    ),
                ]
            ),
            Turn(text="checked 1 requirement, 2 findings"),
            # the agent again
            Turn(calls=[("write", {"file_path": "f.py", "content": "def f():\n    return 2\n"})]),
            Turn(text="fixed"),
        ]
    )
    config = SessionConfig(model="m", workspace=ws, home=tmp_path / "home", review=True)
    session = Session(config, provider)
    events = run(session, "Make f() return 2.")
    finished = events[-1]
    assert isinstance(finished, RunFinished)
    assert finished.status == "completed"
    assert finished.final_text == "fixed"
    sent = [m for m in session.messages if m.meta.get("kind") == "review"]
    assert len(sent) == 1
    assert "f() must return 2" in sent[0].content
    assert "python check.py" not in sent[0].content
    assert not (ws / "review_tmp.txt").exists()  # the review's file was removed
    notes = [e.text for e in events if isinstance(e, Notice) and e.kind == "review"]
    assert any("2 reported, 1 reproduced" in n for n in notes)
    # the reviewer saw the task and the diff, not the agent's messages
    review_request = provider.requests[2]
    first = next(m for m in review_request.messages if m.role == "user")
    assert "Make f() return 2." in first.content
    assert "+    return 1" in first.content


def test_no_findings_finishes_at_once_and_the_review_runs_once(tmp_path):
    ws = repo(tmp_path)
    provider = ScriptedProvider(
        [
            Turn(calls=[("write", {"file_path": "f.py", "content": "x = 1\n"})]),
            Turn(text="done"),
            Turn(text="checked 3 requirements, 0 findings"),
        ]
    )
    config = SessionConfig(model="m", workspace=ws, home=tmp_path / "home", review=True)
    events = run(Session(config, provider), "task")
    assert events[-1].final_text == "done"
    assert len(provider.requests) == 3


def test_review_is_skipped_without_changes(tmp_path):
    ws = repo(tmp_path)
    provider = ScriptedProvider([Turn(text="nothing to change")])
    config = SessionConfig(model="m", workspace=ws, home=tmp_path / "home", review=True)
    run(Session(config, provider), "task")
    assert len(provider.requests) == 1


def test_verified_matches_command_and_output_loosely():
    item = Finding("r", "p", "pytest  -q  t.py", "assert 1 == 2\nsomething")
    assert verified([item], [("pytest -q t.py", "E   assert   1 == 2")])
    assert not verified([item], [("pytest -q t.py", "all passed")])
    assert not verified([item], [("pytest t.py", "assert 1 == 2")])
    # one check out of a longer command line that ran several
    part = Finding("r", "p", "python -c 'print(f(1))'", "f(1)=2.5")
    both = "python -c 'print(f(0))'; python -c 'print(f(1))'"
    assert verified([part], [(both, "f(0)=0.0\nf(1)=2.5\n")])
    assert not verified([part], [(both, "f(0)=0.0\nf(1)=3.5\n")])


def test_step_notices_arrive_after_their_step(tmp_path):
    provider = ScriptedProvider(
        [
            Turn(calls=[("glob", {"pattern": "*"})]),
            Turn(calls=[("glob", {"pattern": "*"})]),
            Turn(text="ok"),
        ]
    )
    config = SessionConfig(
        model="m", workspace=tmp_path, home=tmp_path / "home", step_notices={1: "report now"}
    )
    session = Session(config, provider)
    run(session, "task")
    notes = [m for m in session.messages if m.meta.get("kind") == "step"]
    assert [m.content for m in notes] == ["report now"]
    assert session.messages.index(notes[0]) < len(session.messages) - 3


def test_switching_models_forgets_what_the_old_one_taught(tmp_path):
    from karox6.core.messages import Message, ToolCall

    session = Session(
        SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home"),
        ScriptedProvider([]),
        messages=[
            Message("user", "task"),
            Message(
                "assistant",
                "",
                tool_calls=[ToolCall("c1", "glob", "{}", extra={"thought_signature": "s"})],
                extra={"thinking_blocks": ["signed"]},
            ),
        ],
    )
    session._learned_window = 1000
    session.forget_model_state(provider_changed=False)
    assert session._learned_window is None
    assert session.messages[1].extra  # same provider: signatures stay
    session.forget_model_state(provider_changed=True)
    assert session.messages[1].extra == {}
    assert session.messages[1].tool_calls[0].extra == {}
    assert [m.role for m in session.messages] == ["user", "assistant"]  # history stays


def test_review_sees_committed_changes_and_diffs_against_start_head(tmp_path):
    import shlex
    import sys

    ws = repo(tmp_path)
    py = shlex.quote(sys.executable.replace("\\", "/"))
    cmd = (
        f"{py} -c "
        + shlex.quote("from pathlib import Path; Path('base.txt').write_text('updated\\n')")
        + '; git add base.txt; git commit -qm "update base"'
    )
    provider = ScriptedProvider(
        [
            Turn(calls=[("bash", {"command": cmd})]),
            Turn(text="done"),
            Turn(text="checked 1 requirement, 0 findings"),
        ]
    )
    config = SessionConfig(model="m", workspace=ws, home=tmp_path / "home", review=True)
    events = run(Session(config, provider), "Update base.txt to updated.")
    assert events[-1].status == "completed"
    # Review must run (request index 2) and see both the changed file and its diff vs start HEAD.
    assert len(provider.requests) == 3
    review_user = next(m for m in provider.requests[2].messages if m.role == "user")
    assert "- base.txt" in review_user.content
    assert "-base" in review_user.content
    assert "+updated" in review_user.content


def test_review_git_diff_after_commit_rename_delete_unborn_and_nongit(tmp_path):
    from karox6.core.review import git_diff
    from karox6.tools.files import FileTracker

    # 1. Edit, rename, delete + commit against start HEAD
    ws = repo(tmp_path)
    (ws / "keep.py").write_text("old_val = 1\n", encoding="utf-8")
    (ws / "move.py").write_text("def moved():\n    return 1\n", encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "add files")

    tracker = FileTracker(ws)
    (ws / "keep.py").write_text("old_val = 2\n", encoding="utf-8")
    git(ws, "mv", "move.py", "moved.py")
    git(ws, "rm", "-q", "base.txt")
    git(ws, "add", "keep.py")
    git(ws, "commit", "-qm", "edit rename delete")

    files = tracker.changed_files()
    assert files == ["base.txt", "keep.py", "move.py", "moved.py"]
    diff = git_diff(ws, files, base=tracker.git_base)
    assert "-old_val = 1" in diff
    assert "+old_val = 2" in diff
    assert "-base" in diff
    assert "rename from move.py" in diff
    assert "rename to moved.py" in diff
    # Pure 100% rename must not be duplicated as a brand-new /dev/null file.
    assert "+++ b/moved.py" not in diff

    # 2. Repo with no commits at start -> first commit is visible in diff
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    git(unborn, "init", "-q")
    git(unborn, "config", "user.email", "t@example.com")
    git(unborn, "config", "user.name", "t")
    unborn_tracker = FileTracker(unborn)
    (unborn / "fresh.py").write_text("hello = 1\n", encoding="utf-8")
    git(unborn, "add", "fresh.py")
    git(unborn, "commit", "-qm", "init")
    unborn_files = unborn_tracker.changed_files()
    assert unborn_files == ["fresh.py"]
    unborn_diff = git_diff(unborn, unborn_files, base=unborn_tracker.git_base)
    assert "+hello = 1" in unborn_diff

    # 3. Non-git directory returns empty diff without crashing
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.py").write_text("x = 1\n", encoding="utf-8")
    plain_tracker = FileTracker(plain)
    assert git_diff(plain, ["a.py"], base=plain_tracker.git_base) == ""
