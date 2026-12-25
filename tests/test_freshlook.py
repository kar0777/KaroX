"""--fresh-look: a newly built page is looked at in pictures once before finishing."""

from __future__ import annotations

import asyncio

from karox6.core import freshlook, freshread
from karox6.core.config import SessionConfig
from karox6.core.messages import Message, Usage
from karox6.core.session import Session
from karox6.providers.base import ModelResponse, ProviderError
from karox6.providers.scripted import ScriptedProvider, Turn
from karox6.tools.browser import PageScreenshotTool

STYLE = "<style>@media (prefers-color-scheme: dark) { body { color: #fff } }</style>"
CODE = "<script>\n" + "function add(a, b) { return a + b; }\n" * 120 + "</script>"
WRITE = Turn(calls=[("write", {"file_path": "index.html", "content": STYLE + CODE})])


class Provider(ScriptedProvider):
    """The scripted conversation, with answers of their own for the two side requests."""

    def __init__(self, turns, read="", look="", slow=0):
        super().__init__(turns)
        self.slow = slow  # the side answers come after this many requests of the conversation
        self.aside = {"finished code": read, "pictures": look}
        self.looks = []

    async def complete(self, request, on_delta=None):
        for word, script in self.aside.items():
            if word in request.system and len(request.messages) == 1:
                answer = script.pop(0) if isinstance(script, list) else script
                self.looks.append(request)
                while len(self.requests) < self.slow:
                    await asyncio.sleep(0.01)
                if isinstance(answer, Exception):
                    raise answer
                usage = Usage(input_tokens=10, output_tokens=5, requests=1)
                return ModelResponse(Message("assistant", answer), usage, "stop", "scripted")
        await asyncio.sleep(0.02)  # a side request that is out gets its turn
        return await super().complete(request, on_delta)


def run(tmp_path, provider, pictures=(b"\x89PNG1", b"\x89PNG2", b"\x89PNG3"), broken=(), **options):
    config = SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home", **options)
    session = run.session = Session(config, provider)
    tool = PageScreenshotTool("no-browser")
    seen = []

    async def views(page, shots, wait):
        seen.append((page.name, len(shots)))
        return list(pictures)[: len(shots)], len(seen) in broken  # broken: by turn, from 1

    tool.views = views
    session._tool_map["page_screenshot"] = tool

    async def collect():
        return [event async for event in session.run("make a page")]

    events = asyncio.run(collect())
    said = [m.content for m in session.messages if m.meta.get("kind") == "fresh_read"]
    return events[-1], said, seen


def test_what_is_seen_goes_back_with_what_is_read(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="fixed")]
    provider = Provider(turns, read="1. add() is wrong", look="1. The icon is huge")
    done, said, seen = run(tmp_path, provider, fresh_read=True, fresh_look=True)
    assert done.final_text == "fixed"
    assert seen == [("index.html", 3)]
    assert len(said) == 1
    assert said[0].index("add() is wrong") < said[0].index("The icon is huge")
    look = next(r for r in provider.looks if "pictures" in r.system)
    assert len(look.messages[0].images) == 3
    assert "make a page" in look.messages[0].content
    assert "Picture 2: the same with the system set to dark" in look.messages[0].content
    assert look.tools == []


def test_the_agent_gets_the_pictures_the_claims_are_about(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="fixed")]
    provider = Provider(turns, look="1. The icon is huge")
    run(tmp_path, provider, fresh_look=True)
    shown = provider.looks[0].messages[0].images
    assert [i["path"] for m in provider.requests[-1].messages for i in m.images] == [
        i["path"] for i in shown
    ]
    work = tmp_path / "read"
    work.mkdir()
    provider = Provider(turns, read="1. add() is wrong", look="NOTHING")
    run(work, provider, fresh_read=True, fresh_look=True)
    assert not any(m.images for m in provider.requests[-1].messages)


def test_nothing_seen_no_picture_or_a_refusal_ends_the_run_as_it_was(tmp_path):
    refused = ProviderError("bad_request", "no image input")
    cases = [("NOTHING", True), (refused, True), ("1. The icon is huge", False)]
    for number, (answer, pictures) in enumerate(cases):
        work = tmp_path / str(number)
        work.mkdir()
        provider = Provider([WRITE, Turn(text="built")], look=answer)
        done, said, _seen = run(
            work, provider, (b"1", b"2", b"3") if pictures else (), fresh_look=True
        )
        assert (done.status, done.final_text, said) == ("completed", "built", [])


def test_after_a_repair_the_page_is_compared_with_itself_once(tmp_path):
    repair = Turn(calls=[("write", {"file_path": "index.html", "content": STYLE + CODE + "<p>"})])
    turns = [WRITE, Turn(text="built"), repair, Turn(text="mended"), repair, Turn(text="done")]
    provider = Provider(turns, look=["1. The icon is huge", "1. The lines moved", "never asked"])
    done, said, seen = run(tmp_path, provider, fresh_look=True)
    assert (done.final_text, len(seen), len(provider.looks)) == ("done", 2, 2)
    assert "The lines moved" in said[1]
    assert "undoing" in said[1]
    second = provider.looks[1].messages[0]
    assert len(second.images) == 6
    assert second.images[0] == provider.looks[0].messages[0].images[0]
    assert "Picture 3: BEFORE, picture 4: AFTER (the same with the system set to dark)" in (
        second.content
    )


def test_no_second_look_when_nothing_was_changed(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="the claim is wrong")]
    provider = Provider(turns, look=["1. The icon is huge", "never asked"])
    done, said, seen = run(tmp_path, provider, fresh_look=True)
    assert (done.final_text, len(said), len(seen)) == ("the claim is wrong", 1, 1)


def test_off_unless_asked(tmp_path):
    provider = Provider([WRITE, Turn(text="built")], look="1. The icon is huge")
    done, said, seen = run(tmp_path, provider)
    assert (done.final_text, said, seen) == ("built", [], [])


def test_which_page_and_which_pictures():
    assert freshlook.page_of(["a.js", "about.html"]) == "about.html"
    assert freshlook.page_of(["x/index.html", "index.html", "b.html"]) == "index.html"
    assert freshlook.page_of(["a.html", "b.html"]) is None
    assert freshlook.page_of(["a.py"]) is None
    assert len(freshlook.views({"index.html": "<p>"})) == 2
    assert len(freshlook.views({"index.html": "", "s.css": "prefers-color-scheme"})) == 3
    assert freshread.claims("**Nothing.**", "nothing") == ""
    assert (
        freshread.claims("NOTHING\n\nI compared all four pictures place by place.", "nothing") == ""
    )
    assert freshread.claims("Nothing is centred: 1. The icon", "nothing") != ""


READ = Turn(calls=[("read", {"file_path": "index.html"})])
BOTH = {"fresh_read": True, "fresh_look": True, "fresh_early": True}


def again(text, size=1):
    page = {"file_path": "index.html", "content": (STYLE + CODE) * size + text}
    return Turn(calls=[("write", page)])


def test_early_both_come_with_the_first_step_that_writes_nothing(tmp_path):
    turns = [WRITE, READ, again("<p>"), READ, Turn(text="built")]
    provider = Provider(turns, read="1. add() is wrong", look=["1. The icon is huge", "NOTHING"])
    done, said, seen = run(tmp_path, provider, **BOTH)
    assert (done.final_text, len(said)) == ("built", 1)
    assert said[0].startswith("While you test")
    assert "Before you finish" not in said[0]
    assert "add() is wrong" in said[0]
    assert "The icon is huge" in said[0]
    assert any(m.images for m in provider.requests[-1].messages)
    # at the end only the comparison
    assert (len(seen), len(provider.looks)) == (2, 3)
    assert "BEFORE" in provider.looks[2].messages[0].content
    assert list((tmp_path / "home").rglob("before-early-read/index.html"))


def notice_before_request(provider):
    """The number of the first request of the conversation that holds the claims."""
    for n, request in enumerate(provider.requests, 1):
        if any(m.meta.get("kind") == "fresh_read" for m in request.messages):
            return n
    return None


def test_early_the_agent_goes_on_while_it_is_read(tmp_path):
    turns = [WRITE, READ, READ, READ, READ, READ, READ, Turn(text="built")]
    provider = Provider(turns, read="1. add() is wrong", slow=4)
    done, said, _seen = run(tmp_path, provider, fresh_read=True, fresh_early=True)
    assert (done.final_text, len(said)) == ("built", 1)
    # asked after the second request, answered only once the fourth was made
    assert notice_before_request(provider) in (5, 6, 7)


def test_early_an_answer_still_out_is_waited_for_at_the_end(tmp_path):
    async def late(request):
        await asyncio.sleep(0.3)

    provider = Provider([WRITE, READ, Turn(text="built"), Turn(text="fixed")], read="1. x")
    plain = provider.complete

    async def complete(request, on_delta=None):
        if len(request.messages) == 1 and "finished code" in request.system:
            await late(request)
        return await plain(request, on_delta)

    provider.complete = complete
    done, said, _seen = run(tmp_path, provider, fresh_read=True, fresh_early=True)
    assert (done.final_text, len(said)) == ("fixed", 1)
    assert notice_before_request(provider) == 4


def test_early_a_run_that_ends_takes_its_question_back(tmp_path):
    provider = Provider([WRITE, READ, Turn(error=ProviderError("auth", "no"))], read="1. x")
    provider.slow = 99  # never answered
    done, said, _seen = run(tmp_path, provider, fresh_read=True, fresh_early=True)
    assert (done.status, said) == ("error", [])


def test_early_a_page_that_breaks_off_is_left_to_the_agent_first(tmp_path):
    turns = [WRITE, READ, READ, again("<p>"), READ, READ, Turn(text="built")]
    provider = Provider(turns, read="1. add() is wrong", look=["NOTHING", "never asked"])
    done, said, seen = run(tmp_path, provider, broken=(1,), **BOTH)
    assert (done.final_text, len(said)) == ("built", 1)
    assert said[0].startswith("While you test")
    assert (len(seen), len(provider.looks)) == (2, 2)  # not opened again before a change
    assert (
        "<p>" in next(r for r in provider.looks if r.system == freshread.SYSTEM).messages[0].content
    )
    # one that never works is read and looked at before the end, as without --fresh-early
    work = tmp_path / "never"
    work.mkdir()
    provider = Provider([WRITE, READ, Turn(text="built"), Turn(text="fixed")], look="1. Black")
    done, said, seen = run(work, provider, broken=(1, 2), **BOTH)
    assert (done.final_text, len(said), len(seen)) == ("fixed", 1, 2)
    assert said[0].startswith("Before you finish")


def test_early_a_build_that_grew_much_is_read_again_before_the_end(tmp_path):
    options = {"fresh_read": True, "fresh_early": True}
    turns = [WRITE, READ, again("", 2), Turn(text="built"), Turn(text="fixed")]
    provider = Provider(turns, read=["1. add() is wrong", "1. add() is there twice"])
    done, said, _seen = run(tmp_path, provider, **options)
    assert (done.final_text, len(said)) == ("fixed", 2)
    assert said[1].startswith("Before you finish")
    work = tmp_path / "little"
    work.mkdir()
    turns = [WRITE, READ, again("<p>"), Turn(text="built")]
    provider = Provider(turns, read=["1. add() is wrong", "never asked"])
    done, said, _seen = run(work, provider, **options)
    assert (done.final_text, len(said)) == ("built", 1)


def test_early_leaves_an_existing_project_alone(tmp_path):
    (tmp_path / "old.js").write_text("let a = 1;")
    provider = Provider([WRITE, READ, Turn(text="built")], read="1. x", look="1. y")
    done, said, seen = run(tmp_path, provider, **BOTH)
    assert (done.final_text, said, seen, provider.looks) == ("built", [], [], [])


def test_the_second_look_belongs_to_the_message_of_the_first(tmp_path):
    provider = Provider([WRITE, Turn(text="done"), Turn(text="blue now")], look="NOTHING")
    _end, _said, seen = run(tmp_path, provider, fresh_look=True)
    assert len(seen) == 1
    session = run.session

    async def again():
        (tmp_path / "index.html").write_text(STYLE + CODE + "<p>blue", encoding="utf-8")
        return [event async for event in session.run("make it blue")]

    asyncio.run(again())
    assert len(seen) == 1
