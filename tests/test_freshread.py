"""--fresh-read: newly built files are read once more against the task before finishing."""

from __future__ import annotations

import asyncio
import json

from karox6.core import freshread
from karox6.core.config import SessionConfig
from karox6.core.events import RunFinished
from karox6.core.messages import Message
from karox6.core.session import Session
from karox6.providers.base import ProviderError
from karox6.providers.scripted import ScriptedProvider, Turn


def config(tmp_path, **kwargs):
    return SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home", **kwargs)


def run(session, prompt="task"):
    async def collect():
        return [event async for event in session.run(prompt)]

    return asyncio.run(collect())


def finish(events):
    assert isinstance(events[-1], RunFinished)
    return events[-1]


PAGE = "<html><script>\n" + "function add(a, b) { return a + b; }\n" * 120 + "</script></html>"
WRITE = Turn(calls=[("write", {"file_path": "index.html", "content": PAGE})])


def notices(session, kind="fresh_read"):
    return [m.content for m in session.messages if m.meta.get("kind") == kind]


def test_claims_go_back_to_the_agent_once(tmp_path):
    provider = ScriptedProvider(
        [WRITE, Turn(text="built"), Turn(text="1. add() adds refunds"), Turn(text="fixed")]
    )
    session = Session(config(tmp_path, fresh_read=True), provider)
    done = finish(run(session, "Refunds are subtracted."))
    assert (done.status, done.final_text) == ("completed", "fixed")
    (told,) = notices(session)
    assert told.endswith("1. add() adds refunds")
    kept = session.store.dir / "before-fresh-read" / "index.html"
    assert kept.read_text(encoding="utf-8") == PAGE  # as it was before the repair
    read = provider.requests[2]
    assert read.tools == []
    assert read.system == freshread.SYSTEM
    assert len(read.messages) == 1  # nothing of the agent's own conversation
    assert "Refunds are subtracted." in read.messages[0].content
    assert "function add(a, b)" in read.messages[0].content
    assert "built" not in read.messages[0].content.replace(freshread.ASK, "")


def test_no_fault_or_no_answer_ends_the_run_as_it_was(tmp_path):
    for number, last in enumerate(
        (Turn(text="NO FAULTS"), Turn(error=ProviderError("bad_request", "no")))
    ):
        work = tmp_path / str(number)
        work.mkdir()
        session = Session(
            config(work, fresh_read=True), ScriptedProvider([WRITE, Turn(text="built"), last])
        )
        done = finish(run(session))
        assert (done.status, done.final_text) == ("completed", "built")
        assert notices(session) == []


def test_only_something_built_from_nothing_is_read(tmp_path):
    before = freshread.listing(tmp_path)
    assert before == {}
    (tmp_path / "data.csv").write_text("1,2\n" * 900, encoding="utf-8")
    (tmp_path / "new.py").write_text("y = 2\n" * 900, encoding="utf-8")
    (tmp_path / "lib.min.js").write_text("y = 2\n" * 900, encoding="utf-8")
    for folder in ("home/sessions", "node_modules/x", "myenv/lib"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "own.py").write_text("y = 2\n" * 900, encoding="utf-8")
    (tmp_path / "myenv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    now = freshread.listing(tmp_path, ("home",))
    assert list(freshread.new_sources(tmp_path, before, now)) == ["new.py"]
    assert freshread.new_sources(tmp_path, {"old.py": 5}, now) == {}  # a project was there
    assert freshread.new_sources(tmp_path, {}, {"new.py": 5_000_000}) == {}
    (tmp_path / "new.py").write_text("print(1)", encoding="utf-8")
    assert freshread.new_sources(tmp_path, before, freshread.listing(tmp_path, ("home",))) == {}


def test_a_limit_keeps_the_answer_and_a_later_message_is_not_read(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="1. wrong"), WRITE, WRITE, WRITE, WRITE, WRITE]
    work = tmp_path / "limit"
    work.mkdir()
    session = Session(config(work, fresh_read=True, max_steps=7), ScriptedProvider(turns))
    done = finish(run(session))
    assert (done.status, done.final_text) == ("limit", "built")
    work = tmp_path / "short"
    work.mkdir()
    session = Session(config(work, fresh_read=True, max_steps=5), ScriptedProvider(turns))
    assert finish(run(session)).status == "completed"  # too few steps left to repair
    work = tmp_path / "later"
    work.mkdir()
    provider = ScriptedProvider([Turn(text="hello"), WRITE, Turn(text="built")])
    session = Session(config(work, fresh_read=True), provider)
    run(session, "hi")
    assert finish(run(session, "build it")).final_text == "built"
    assert len(provider.requests) == 3


def test_a_big_project_is_not_listed(tmp_path, monkeypatch):
    monkeypatch.setattr(freshread, "MAX_ENTRIES", 3)
    for number in range(5):
        (tmp_path / f"{number}.py").write_text("", encoding="utf-8")
    assert freshread.listing(tmp_path) is None
    assert freshread.new_sources(tmp_path, None, {}) == {}


def test_bulk_data_is_cut_and_code_is_not():
    rows = [f'A{n},2026-01-02,"Shelf, tall",{n}.50,0.1,refunded' for n in range(300)]
    code = ["const amount = q * p * (1 - d);", "call(a, 1, b, 2);", "return [1, 2, 3, 4, 5];"] * 20
    text = freshread.cut_data("\n".join([*code, *rows, *code]))
    assert "[cut by the reader: 260 more rows like these]" in text
    assert text.count("const amount") == 40
    assert text.count("return [1, 2") == 40
    long = freshread.cut_data("const D = " + json.dumps(list(range(3000))))
    assert "characters of data]" in long
    assert len(long) < 1700
    assert long.endswith("2999]")
    packed = "const a=1;function f(x){return x*2}" * 100  # code on one line stays whole
    rules = "\n".join(f'add_rule("r{n}", {n}, True, calc_{n})' for n in range(80))
    assert freshread.cut_data(packed) == packed
    assert freshread.cut_data(rules) == rules


def test_no_faults_is_understood():
    for reply in ("NO FAULTS", "**No faults.**", "", "  "):
        assert freshread.claims(reply) == ""
    assert freshread.claims("I followed every rule: 2 + 2 is 4.\n\nNO FAULTS") == ""
    assert freshread.claims("**NO FAULTS**\n\nI followed every rule.") == ""
    assert freshread.claims("No faults in the parser, but:\n1. refunds are added")
    assert freshread.claims("1. The total is wrong") == "1. The total is wrong"


def test_the_flag_is_off_by_default(tmp_path):
    session = Session(config(tmp_path), ScriptedProvider([WRITE, Turn(text="built")]))
    assert finish(run(session)).final_text == "built"
    assert isinstance(session.messages[-1], Message)


def test_a_cut_report_says_so():
    from karox6.core import freshread

    assert "left out" in freshread.claims("fault " * 3000)
    assert "left out" not in freshread.claims("one fault")
