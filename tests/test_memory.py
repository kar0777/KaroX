import asyncio
import json

import pytest
from tests.scripted import ScriptedProvider, Turn

from karox6.core import memory
from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.core.store import SessionStore


def new_session(tmp_path, workspace, *turns):
    config = SessionConfig(model="m", workspace=workspace, home=tmp_path / "home", memory=True)
    return Session(config, ScriptedProvider(list(turns)))


async def talk(session, *texts):
    for text in texts:
        async for _ in session.run(text):
            pass
    return [m.content for m in session.messages if m.meta.get("kind") == "memory"]


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


def write(path):
    return ("write", {"file_path": path, "content": "x"})


def test_a_new_session_knows_what_the_last_one_in_the_project_did(tmp_path, work):
    missed = ("edit", {"file_path": "docs/none.md", "old_string": "a", "new_string": "b"})
    first = new_session(
        tmp_path, work, Turn(calls=[missed, write("docs/notes.md")]), Turn(text="done")
    )
    assert asyncio.run(talk(first, "Write the notes\nin markdown")) == []
    second = new_session(tmp_path, work, Turn(text="ok"), Turn(text="ok"))
    (note,) = asyncio.run(talk(second, "go on", "and on"))  # once, with the first message
    assert note.endswith("'Write the notes', worked on docs/notes.md")  # not the failed edit
    elsewhere = new_session(tmp_path, tmp_path, Turn(text="ok"))
    assert asyncio.run(talk(elsewhere, "go on")) == []


def test_work_taken_back_by_undo_is_not_told(tmp_path, work):
    session = new_session(tmp_path, work, Turn(calls=[write("a.md")]), Turn(text="done"))
    asyncio.run(talk(session, "Write a"))
    session.store.reset([])
    session.messages = []
    session.provider = ScriptedProvider([Turn(calls=[write("b.md")]), Turn(text="done")])
    asyncio.run(talk(session, "Write b"))
    note = memory.earlier_work(tmp_path / "home", work, "other")
    assert "'Write b', worked on b.md" in note
    assert "a.md" not in note


def test_a_damaged_call_and_an_endless_path_do_no_harm(tmp_path, work):
    store = SessionStore(tmp_path / "home", "s1")
    store.append("meta", workspace=str(work))
    calls = [("c1", "{"), ("c2", {"file_path": "x" * 60_000}), ("c3", {"file_path": "real.md"})]
    calls = [
        {"id": i, "name": "write", "arguments": a if isinstance(a, str) else json.dumps(a)}
        for i, a in calls
    ]
    store.append("message", message={"role": "user", "content": "go"})
    store.append("message", message={"role": "assistant", "content": "", "tool_calls": calls})
    for call in calls:
        store.append(
            "message", message={"role": "tool", "content": "ok", "tool_call_id": call["id"]}
        )
    assert memory.earlier_work(tmp_path / "home", work, "other").endswith("'go', worked on real.md")


def test_a_stop_while_the_memory_is_read_ends_the_run_as_any_other(tmp_path, work, monkeypatch):
    async def stopped(*_args):
        raise asyncio.CancelledError

    session = new_session(tmp_path, work, Turn(text="never"))
    monkeypatch.setattr(session.loop, "_tell_memory", stopped)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(talk(session, "go"))
    last = json.loads(session.store.path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["kind"] == "event"
    assert "cancelled" in json.dumps(last)
