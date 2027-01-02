"""fint: the second model reads the change once, the first one repairs."""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from karox6.core.messages import Price, Usage
from karox6.core.review import SecondModel, read_faults
from karox6.core.session import Session
from karox6.providers.base import ProviderError
from scripted import ScriptedProvider, Turn
from session_kit import config, finish, run

OLD = "def half(n):\n    return n\n\n\ndef user():\n    return half(4)\n"
WRONG = OLD.replace("return n\n", "return n // 2 + 1\n")
RIGHT = OLD.replace("return n\n", "return n // 2\n")
FAULT = "lib.py half(4) gives 3, should give 2"


def write(text, name="lib.py"):
    return Turn(calls=[("write", {"file_path": name, "content": text})])


def says(*faults):
    return Turn(
        text=json.dumps({"faults": list(faults)}), usage=Usage(input_tokens=8000, output_tokens=400)
    )


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "lib.py").write_text(OLD)
    (root / ".gitignore").write_text("home/\n")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        who = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", *who, *args], cwd=root, check=True)
    return root


def fint(project, first, second, **kwargs):
    """A session of ``first`` whose change ``second`` reads (None: nobody does)."""
    session = Session(config(project, **kwargs), ScriptedProvider(first))
    if second is not None:
        session.review.by = SecondModel(ScriptedProvider(second), "strong", "high", Price(2, 10))
    return session


def asked(session):
    return session.review.by.provider.requests


def notes(session):
    return [m.content for m in session.messages if m.meta.get("kind") == "review"]


def told(events):
    return [e.text for e in events if e.type == "notice" and e.kind == "review"]


def test_a_fault_goes_back_once_and_is_repaired(project):
    first = [write(WRONG), Turn(text="done"), write(RIGHT), Turn(text="halved, now right")]
    session = fint(project, first, [says(FAULT), says("never asked again")])
    end = finish(run(session, "halve it"))
    assert (end.status, end.final_text) == ("completed", "halved, now right")
    assert (project / "lib.py").read_text() == RIGHT
    assert len(asked(session)) == 1
    [note] = notes(session)
    assert f"- {FAULT}\n" in note


def test_what_the_second_model_gets(project):
    session = fint(project, [write(WRONG), write("X = 1\n", "new.py"), Turn(text="ok")], [says()])
    run(session, "halve it")
    [request] = asked(session)
    assert (request.model, request.reasoning_effort, request.tools) == ("strong", "high", [])
    [message] = request.messages
    for part in ("halve it", "2+     return n // 2 + 1", "return half(4)", "new.py", "X = 1"):
        assert part in message.content, part


def test_no_fault_keeps_the_answer(project):
    session = fint(project, [write(RIGHT), Turn(text="done")], [says()])
    events = run(session)
    assert finish(events).final_text == "done"
    assert notes(session) == []
    assert told(events) == [
        "strong reads the change",
        "strong found no fault (8,000 tokens in, 400 out, $0.020)",
    ]


@pytest.mark.parametrize(
    "answer",
    [Turn(error=ProviderError("auth", "no such key")), Turn(text="I could not say"), Turn(text="")],
)
def test_a_failed_review_changes_nothing(project, answer):
    session = fint(project, [write(RIGHT), Turn(text="done")], [answer])
    events = run(session)
    end = finish(events)
    assert (end.status, end.final_text) == ("completed", "done")
    assert told(events)[-1].startswith("no review by strong: ")
    assert asked(session)[0].max_output_tokens == 16_000


@pytest.mark.parametrize("calls", [[], [("read", {"file_path": "lib.py"})], [("write", None)]])
def test_nothing_changed_nothing_asked(project, calls):
    same = [(name, args or {"file_path": "lib.py", "content": OLD}) for name, args in calls]
    first = [Turn(calls=same)] if same else []
    session = fint(project, [*first, Turn(text="it halves")], [says(FAULT)])
    assert told(run(session, "what does it do?")) == []
    assert asked(session) == []


def test_off_without_a_second_model(project):
    session = fint(project, [write(WRONG), Turn(text="done")], None)
    events = run(session)
    assert finish(events).final_text == "done"
    assert told(events) == []


def test_every_turn_is_read_by_itself(project):
    first = [write(RIGHT), Turn(text="one"), write("Y = 2\n", "b.py"), Turn(text="two")]
    session = fint(project, first, [says(), says()])
    run(session, "halve it")
    run(session, "add b")
    _, second = asked(session)
    text = second.messages[0].content
    assert all(part in text for part in ("halve it", "add b", "Y = 2"))
    assert "lib.py lines" not in text


def test_its_price_counts(project):
    session = fint(project, [write(RIGHT), Turn(text="done")], [says()], price=Price(1, 1))
    end = finish(run(session))
    own = (1100 + 50 + 1200 + 50) / 1e6
    assert end.cost_usd == pytest.approx(own + (8000 * 2 + 400 * 10) / 1e6)
    assert end.usage["input_tokens"] == 1100 + 1200 + 8000


def test_no_review_past_a_limit(project):
    session = fint(project, [write(RIGHT), Turn(text="done")], [says(FAULT)], max_steps=2)
    end = finish(run(session))
    assert (end.status, end.final_text) == ("completed", "done")
    assert asked(session) == []


def test_files_that_were_there_untracked_are_not_the_change(project):
    (project / "mine.py").write_text("SECRET_PLAN = 1\n")
    session = fint(project, [write(RIGHT), Turn(text="done")], [says()])
    run(session)
    assert "SECRET_PLAN" not in asked(session)[0].messages[0].content


def test_together_with_final_check(project):
    """Both need the code as the turn found it: one recording serves both."""
    (project / "pytest.ini").write_text("[pytest]\n")
    (project / "test_lib.py").write_text("def test_x():\n    pass\n")
    first = [write(WRONG), Turn(text="done"), Turn(text="it is right")]
    session = fint(project, first, [says(FAULT)], final_check=True)
    assert "final_check" in session.tool_map
    assert finish(run(session)).final_text == "it is right"
    assert session.original is not None
    assert len(notes(session)) == 1


@pytest.mark.parametrize(
    ("text", "faults"),
    [
        ('{"faults": []}', []),
        ('Look:\n```json\n{"faults": ["a {b}", "c"]}\n```', ["a {b}", "c"]),
        ('{"x": 1} {"faults": ["a"]}', ["a"]),
        ('{"faults": ["1", "2", "3", "4", " "]}', ["1", "2", "3"]),
        ('{"faults": [{"file": "x"}]}', ['{"file": "x"}']),
    ],
)
def test_read_faults(text, faults):
    assert read_faults(text) == faults


@pytest.mark.parametrize("text", ["", "no", '{"faults": "none"}', "{" * 50])
def test_read_faults_refuses(text):
    with pytest.raises(ValueError, match="could not be read"):
        read_faults(text)


def test_a_repair_that_could_not_begin_leaves_the_work_finished(project):
    broken = Turn(error=ProviderError("auth", "key revoked"))
    session = fint(project, [write(WRONG), Turn(text="done"), broken], [says(FAULT)])
    events = run(session)
    assert (finish(events).status, finish(events).final_text) == ("completed", "done")
    assert "nothing was repaired: " in told(events)[-1]


def test_no_repair_when_the_review_took_the_last_money(project):
    first = [write(WRONG), Turn(text="done"), write(RIGHT)]
    session = fint(project, first, [says(FAULT)], price=Price(1, 1), max_cost_usd=0.01)
    events = run(session)
    assert (finish(events).status, finish(events).final_text) == ("completed", "done")
    assert FAULT in told(events)[-1]


def test_a_file_git_does_not_know_edited_later(project):
    first = [write("Y = 2\n", "b.py"), Turn(text="1"), write("Y = 3\n", "b.py"), Turn(text="2")]
    session = fint(project, first, [says(), says()])
    run(session, "add b")
    run(session, "three, please")
    text = asked(session)[1].messages[0].content
    assert "Y = 3" in text
    assert "existed before, only partly changed: b.py" in text
    assert text.index("dealt with already") < text.index("add b") < text.index("# The task")


def test_files_committed_in_the_turn(project):
    """The user's own file that was there before goes to nobody, nor does a secret one."""
    (project / "mine.py").write_text("SECRET_PLAN = 1\n")
    commit = "git add -A && git -c user.name=t -c user.email=t@t commit -qm all"
    first = [
        write(RIGHT),
        write("TOKEN=abc123\n", ".env"),
        Turn(calls=[("bash", {"command": commit})]),
        Turn(text="done"),
    ]
    session = fint(project, first, [says()])
    shell = session.shell.flavor
    if shell == "powershell":
        pytest.skip("another shell")
    run(session)
    text = asked(session)[0].messages[0].content
    assert "return n // 2" in text
    assert "SECRET_PLAN" not in text
    assert "abc123" not in text


def test_without_git_it_says_so_once(tmp_path):
    first = [write("A = 1\n"), Turn(text="1"), write("A = 2\n"), Turn(text="2")]
    session = fint(tmp_path, first, [says()])
    assert "not in git" in told(run(session))[0]
    assert told(run(session)) == []


def test_an_empty_reply_that_was_paid_for(project):
    spent = Usage(input_tokens=5000, output_tokens=100)
    empty = Turn(error=ProviderError("empty_response", "nothing", usage=spent))
    session = fint(project, [write(RIGHT), Turn(text="done")], [empty, says()])
    assert finish(run(session)).usage["input_tokens"] == 1100 + 1200 + 5000 + 8000


def test_secrets_stay_here(project):
    """Beside the change stand a key in the code and a file git does not know."""
    key = "sk-ant-" + "a1B2" * 10
    (project / "conf.py").write_text(f'def setting():\n    return "{key}"\n')
    subprocess.run(["git", "add", "conf.py"], cwd=project, check=True)
    (project / "private.py").write_text("def private_thing():\n    return 42\n")
    now = RIGHT + "\n\nV = setting() + private_thing()\n"
    session = fint(project, [write(now), Turn(text="done")], [says()])
    run(session)
    text = asked(session)[0].messages[0].content
    assert "def setting" in text
    assert "[secret removed: " in text
    assert key not in text
    assert "return 42" not in text


def test_what_this_conversation_wrote_is_shown_beside(project):
    first = [write("def helper():\n    return 42\n", "b.py"), Turn(text="1")]
    first += [write(RIGHT + "\n\nV = helper()\n"), Turn(text="2")]
    session = fint(project, first, [says(), says()])
    run(session)
    run(session)
    assert "b.py lines 1-2: helper" in asked(session)[1].messages[0].content


def test_a_review_of_unknown_price(project):
    session = fint(project, [write(RIGHT), Turn(text="done")], [says()], price=Price(1, 1))
    session.review.by.price = None
    assert "price unknown" in told(run(session))[-1]
    assert session.review.unpriced == 1


def test_a_key_in_the_users_words_stays_here(project):
    key = "sk-ant-" + "a1B2" * 10
    session = fint(project, [write(RIGHT), Turn(text="done")], [says()])
    run(session, f"halve it, my key is {key}")
    text = asked(session)[0].messages[0].content
    assert "halve it" in text
    assert key not in text


class Hangs(ScriptedProvider):
    async def complete(self, request, on_delta=None):
        await asyncio.sleep(30)


def test_a_review_that_took_too_long_is_missing_in_the_price(project, monkeypatch):
    monkeypatch.setattr("karox6.core.review.MAX_SECONDS", 0.5)
    session = fint(project, [write(RIGHT), Turn(text="done")], [], price=Price(1, 1))
    session.review.by.provider = Hangs([])
    assert "it took too long" in told(run(session))[-1]
    assert session.review.unpriced == 1


def test_a_repair_that_broke_off_is_an_error(project):
    first = [write(WRONG), Turn(text="done"), write(RIGHT)]
    first.append(Turn(error=ProviderError("bad_request", "no money")))
    end = finish(run(fint(project, first, [says(FAULT)])))
    assert (end.status, end.final_text) == ("error", "done")
