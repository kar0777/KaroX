import asyncio
import json

import pytest

from karox6.context.fold import fold
from karox6.core.messages import Message, ToolCall
from karox6.core.session import Session, SessionConfig
from karox6.providers.scripted import ScriptedProvider, Turn

LONG = "\n".join(f"line {n} of the log" for n in range(1_000))


def talk(*results, name="bash", **meta):
    """A conversation with one tool call per reply."""
    out = [Message("user", "task")]
    for n, text in enumerate(results):
        out.append(Message("assistant", tool_calls=[ToolCall(str(n), name, "{}")]))
        out.append(Message("tool", text, tool_call_id=str(n), name=name, meta=dict(meta)))
    return out


def test_an_old_long_result_becomes_an_excerpt_with_the_place_of_the_whole(tmp_path):
    messages = talk(LONG, *["ok"] * 9)
    saved = fold(messages, tmp_path)
    (whole,) = tmp_path.iterdir()
    assert whole.read_text(encoding="utf-8") == LONG
    short = messages[2]
    assert str(whole) in short.content
    assert short.content.startswith("line 0 ")
    assert "line 999" in short.content
    assert len(short.content) <= len(LONG) - saved
    assert short.tool_call_id == "0"
    assert fold(messages, tmp_path) == 0  # once


@pytest.mark.parametrize(
    "messages",
    [
        talk(*["ok"] * 9, LONG),  # the model has not read it yet
        talk(*["ok"] * 9, LONG, "ok"),  # nor worked with it
        talk(LONG, *["x" * 5_900] * 9),  # the text behind it would cost more than it saves
        talk(LONG, *["ok"] * 9, name="skill"),  # instructions stay
        talk(LONG, *["ok"] * 9, rules=["AGENTS.md"]),  # so do the project's
    ],
)
def test_what_is_new_or_needed_or_not_worth_it_stays_whole(messages, tmp_path):
    before = [m.content for m in messages]
    assert fold(messages, tmp_path) == 0
    assert [m.content for m in messages] == before


@pytest.mark.parametrize(("model", "folded"), [("glm-5.3-flash", 1), ("claude-haiku-5-5", 0)])
def test_a_session_sends_the_excerpt_but_never_to_claude(tmp_path, model, folded):
    (tmp_path / "log.txt").write_text(LONG, encoding="utf-8")
    read = ("read", {"file_path": "log.txt"})
    turns = [Turn(calls=[read]), *[Turn(calls=[("glob", {"pattern": f"{n}*"})]) for n in range(9)]]
    config = SessionConfig(model=model, workspace=tmp_path, home=tmp_path / "home", fold=True)
    provider = ScriptedProvider([*turns, Turn(text="done")])
    session = Session(config, provider)

    async def run():
        async for _ in session.run("look"):
            pass

    asyncio.run(run())
    records = [json.loads(line) for line in session.store.path.open(encoding="utf-8")]
    assert sum(r["kind"] == "fold" for r in records) == folded
    last = next(m for m in provider.requests[-1].messages if m.name == "read")
    assert (len(last.content) < 2_000) == bool(folded)
