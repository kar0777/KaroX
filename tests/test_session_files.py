"""Which files a run changed, snapshots, pictures."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys

import pytest
from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import config, finish, run

from karox6.core.config import SessionConfig
from karox6.core.messages import Message, ToolCall
from karox6.core.session import Session


def test_files_changed_write_edit(tmp_path):
    provider = ScriptedProvider(
        [
            Turn(
                calls=[
                    ("write", {"file_path": "a.txt", "content": "old"}),
                    ("edit", {"file_path": "a.txt", "old_string": "old", "new_string": "new"}),
                ]
            ),
            Turn(text="done"),
        ]
    )
    result = finish(run(Session(config(tmp_path), provider)))
    assert "a.txt" in result.files_changed
    assert (tmp_path / "a.txt").read_text() == "new"


def test_each_run_reports_its_own_files_and_usage(tmp_path):
    provider = ScriptedProvider(
        [
            Turn(calls=[("write", {"file_path": "a.txt", "content": "one"})]),
            Turn(text="done"),
            Turn(text="nothing to change"),
            Turn(calls=[("edit", {"file_path": "a.txt", "old_string": "one", "new_string": "2"})]),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider)
    first = finish(run(session))
    assert first.run_files == ["a.txt"]
    assert first.run_usage == first.usage
    second = finish(run(session))
    assert second.files_changed == ["a.txt"]  # the session's list
    assert second.run_files == []  # this run changed nothing
    assert second.run_usage["requests"] == 1 < second.usage["requests"]
    assert second.run_cost_usd is None  # no price configured
    third = finish(run(session))  # the same file changed again: this run's change too
    assert third.run_files == ["a.txt"]


def test_files_changed_shell_git(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git unavailable")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    python = shlex.quote(sys.executable.replace("\\", "/"))
    command = (
        python
        + " -c "
        + shlex.quote("from pathlib import Path; Path('created.txt').write_text('hi')")
    )
    session = Session(
        config(tmp_path),
        ScriptedProvider([Turn(calls=[("bash", {"command": command})]), Turn(text="done")]),
    )
    assert "created.txt" in finish(run(session)).files_changed


def test_finish_writes_snapshot_and_ignores_own_home(tmp_path):
    provider = ScriptedProvider(
        [Turn(calls=[("write", {"file_path": "pkg/a.txt", "content": "new"})]), Turn(text="ok")]
    )
    session = Session(config(tmp_path), provider)
    result = finish(run(session))
    assert result.files_changed == ["pkg/a.txt"]
    manifest = json.loads(
        (session.store.dir / "submissions" / "01" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["status"] == "completed"
    assert list(manifest["files"]) == ["pkg/a.txt"]
    copied = session.store.dir / "submissions" / "01" / "files" / "pkg" / "a.txt"
    assert copied.read_text(encoding="utf-8") == "new"


def test_snapshot_can_be_disabled(tmp_path):
    session = Session(
        config(tmp_path, snapshot_on_finish=False), ScriptedProvider([Turn(text="ok")])
    )
    finish(run(session))
    assert not (session.store.dir / "submissions").exists()


def test_only_the_newest_pictures_are_resent(tmp_path):
    from karox6.core import pictures

    ws = tmp_path / "ws"
    ws.mkdir()
    session = Session(
        SessionConfig(model="gpt-5", workspace=ws, home=tmp_path / "h"),
        ScriptedProvider([Turn(text="ok")]),
    )

    def add_shot(n: int) -> None:
        picture = tmp_path / f"shot{n}.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([n]))
        call = ToolCall(id=f"c{n}", name="page_screenshot", arguments="{}")
        session.messages.append(Message("assistant", "", tool_calls=[call]))
        session.messages.append(
            Message(
                "tool",
                f"shot {n}",
                tool_call_id=f"c{n}",
                name="page_screenshot",
                images=[{"path": str(picture), "media_type": "image/png"}],
            )
        )

    def sent() -> list[str]:
        request = session.requests.build()
        return [i["path"].rsplit("shot", 1)[1] for m in request.messages for i in m.images]

    session.messages.append(Message("user", "build it"))
    for n in range(pictures.MAX_LIVE_PICTURES):
        add_shot(n)
    assert len(sent()) == pictures.MAX_LIVE_PICTURES  # all, up to the limit
    add_shot(98)
    after_trim = sent()
    assert len(after_trim) == pictures.KEEP_PICTURES
    assert after_trim[-1] == "98.png"
    add_shot(99)
    assert sent()[:-1] == after_trim  # the prefix stays put until the next trim
    notes = [m.content for m in session.requests.build().messages if "not resent" in m.content]
    assert notes  # the model is told an older picture was left out
    assert sum(len(m.images) for m in session.messages) == pictures.MAX_LIVE_PICTURES + 2


@pytest.mark.parametrize(
    ("name", "offered"),
    [
        ("index.js", False),
        ("pyproject.toml", True),
        ("sdk/python/pkg/sums_test.py", True),  # tests deep in a project of many languages
        ("tools/build.py", False),
    ],
)
def test_final_check_is_offered_only_where_pytest_is(tmp_path, name, offered):
    ws = tmp_path / "ws"
    (ws / name).parent.mkdir(parents=True)
    (ws / name).write_text("")
    for args in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)
    session = Session(config(ws, final_check=True), ScriptedProvider([]))
    assert ("final_check" in {t.name for t in session.tools}) is offered
    assert ("call final_check once" in session.system_prompt) is offered
