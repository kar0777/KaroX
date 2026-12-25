from pathlib import Path

import pytest

from karox6.core.store import SessionStore, recent_sessions, resume_kwargs


def _session(home: Path, sid: str, workspace: Path) -> None:
    store = SessionStore(home, sid)
    store.append("meta", session_id=sid, workspace=str(workspace))
    store.append("message", message={"role": "user", "content": f"task in {workspace.name}"})


def test_resume_stays_in_its_project(tmp_path: Path) -> None:
    home, a, b = tmp_path / "home", tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _session(home, "s-a", a)
    _session(home, "s-b", b)  # the newest overall
    assert resume_kwargs(home, "last", workspace=a)["session_id"] == "s-a"
    assert [sid for sid, _ in recent_sessions(home, workspace=a)] == ["s-a"]
    with pytest.raises(ValueError, match="belongs to"):
        resume_kwargs(home, "s-b", workspace=a)
    with pytest.raises(ValueError, match="no session"):
        resume_kwargs(home, "last", workspace=tmp_path / "c")
    assert resume_kwargs(home, "s-b")["session_id"] == "s-b"  # no project given: as before


def test_a_fork_and_a_picture_first_session_have_a_title(tmp_path: Path) -> None:
    task = {"role": "user", "content": "\nFix the login\nplease"}
    note = {"role": "user", "content": "a note", "meta": {"kind": "note"}}
    picture = {"role": "user", "content": ""}
    fork = SessionStore(tmp_path, "fork")
    fork.append("meta", session_id="fork")
    fork.append("reset", messages=[note, task])
    shown = SessionStore(tmp_path, "shown")
    shown.append("meta", session_id="shown")
    for message in (picture, note, task):
        shown.append("message", message=message)
    assert {title for _id, title in recent_sessions(tmp_path)} == {"Fix the login"}
