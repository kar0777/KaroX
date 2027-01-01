"""A local model gets ready while the first message is typed."""

import asyncio
import socket

import pytest
from tests.fake_model import FakeModel, Reply
from tests.scripted import ScriptedProvider, Turn
from tests.tui_kit import FakeTerm, make_app

from karox6.chat_ahead import FILLER
from karox6.core.config import SessionConfig
from karox6.core.messages import Message
from karox6.providers.base import ProviderError

LOCAL = "http://127.0.0.1:11434/v1"


class LocalModel(ScriptedProvider):
    def __init__(self, turns, reads=0.0, picky=False):
        super().__init__(turns)
        self.picky, self.aheads = picky, []
        self.reads, self.log, self.expected = reads, [], True
        self.last = "all" if picky else "read"

    async def load(self, model):
        self.log.append(f"load {model}")
        await asyncio.sleep(0)

    async def complete(self, request, on_delta=None):
        text = request.messages[-1].content if request.messages else "read"
        text = "all" if text == FILLER else text
        self.log.append(text)
        if text == "read" and self.picky:
            raise ProviderError("invalid_request", "No user query found in messages.")
        if text in ("read", "all"):
            try:
                await asyncio.sleep(self.reads)
            except asyncio.CancelledError:
                self.log.append("stopped")
                raise
            self.aheads.append(request)
            return None
        return await ScriptedProvider.complete(self, request, on_delta)


class SlowTyper(FakeTerm):
    """Types the first line once the model has something to read."""

    async def read_line(self, prompt):
        for _ in range(500 if self.model.expected else 5):
            if self.model.log[-1:] in (["all"], [self.model.last]):
                break
            await asyncio.sleep(0.02)
        return await super().read_line(prompt)


def chat(tmp_path, provider, url=LOCAL, lines=("hello", "/quit")):
    opened = []

    async def initialize(app):
        opened.append(1)
        await asyncio.sleep(0)
        return {}

    provider.expected = url == LOCAL
    term = SlowTyper(lines)
    term.model = provider
    app, _ = make_app(tmp_path, [], term, initialize=initialize, effort_base_url=url)
    app.provider = provider
    assert isinstance(app.config, SessionConfig)
    asyncio.run(app.run())
    return app, opened


def test_the_instructions_are_read_before_the_first_message(tmp_path):
    model = LocalModel([Turn(text="hi")])
    app, opened = chat(tmp_path, model)
    assert model.log[:3] == ["load test", "read", "hello"]
    first = model.requests[0]
    ahead = model.aheads[0]
    assert (ahead.system, ahead.tools) == (first.system, first.tools)
    assert ahead.max_output_tokens == 1
    assert [m.content for m in app.session.messages] == ["hello", "hi"]  # no trace of it
    assert opened == [1]


def test_the_first_message_does_not_wait_for_it(tmp_path):
    model = LocalModel([Turn(text="hi")], reads=60)
    app, _ = chat(tmp_path, model)
    assert model.log[:4] == ["load test", "read", "stopped", "hello"]
    assert app.session.messages[-1].content == "hi"


@pytest.mark.parametrize("url", [None, "https://api.openai.com/v1"])
def test_a_paid_model_is_asked_nothing_early(tmp_path, url):
    model = LocalModel([Turn(text="hi")])
    chat(tmp_path, model, url)
    assert model.log == ["hello"]


def test_leaving_the_chat_ends_it(tmp_path):
    model = LocalModel([], reads=60)
    chat(tmp_path, model, lines=("/quit",))
    assert model.log == ["load test", "read", "stopped"]


def test_a_server_that_insists_on_a_user_message_gets_one(tmp_path):
    model = LocalModel([Turn(text="hi")], picky=True)
    chat(tmp_path, model)
    assert model.log == ["load test", "read", "all", "hello", "load test", "all"]


def test_between_messages_the_conversation_is_read(tmp_path):
    model = LocalModel([Turn(text="hi"), Turn(text="bye")])
    app, _ = chat(tmp_path, model, lines=("hello", "more", "/quit"))
    assert model.log[:6] == ["load test", "read", "hello", "load test", "all", "more"]
    assert [m.content for m in model.aheads[1].messages] == ["hello", "hi", FILLER]
    assert [m.content for m in app.session.messages] == ["hello", "hi", "more", "bye"]


def test_a_stopped_turn_is_not_read_again_and_a_new_model_is(tmp_path):
    model = LocalModel([])
    app, _ = make_app(tmp_path, [], SlowTyper(()), effort_base_url=LOCAL)
    app.provider = app.session.provider = model

    async def talk():
        async def stopped(action, phase):
            return "cancelled"

        app.work.run_turn = stopped
        await app.turn("hello")
        await asyncio.sleep(0.05)
        assert model.log == []
        app.models.switch("other")
        await asyncio.sleep(0.05)
        app.sessions.start_new()
        await asyncio.sleep(0.05)
        await app.close()

    asyncio.run(talk())
    assert model.log == ["load other", "read", "load other", "read"]


def test_a_reading_that_was_replaced_starts_nothing(tmp_path):
    """A model that is loaded in the same moment another one is chosen."""
    model = LocalModel([])
    app, _ = make_app(tmp_path, [], SlowTyper(()), effort_base_url=LOCAL)
    app.provider = app.session.provider = model

    async def talk():
        app.ahead.start()
        first = app.ahead._task
        while model.log != ["load test"]:
            await asyncio.sleep(0)
        app.ahead._task = None  # its cancellation comes too late to be seen
        app.ahead.start()
        await asyncio.sleep(0.05)
        assert first.done()
        await app.close()

    asyncio.run(talk())
    assert model.log == ["load test", "load test", "read"]


def test_compacting_does_not_wait_for_it_and_the_short_version_is_read(tmp_path):
    model = LocalModel([], reads=60)
    app, _ = make_app(tmp_path, [], SlowTyper(()), effort_base_url=LOCAL)
    app.provider = app.session.provider = model

    async def talk():
        app.session.extend([Message("user", "a"), Message("assistant", "b"), Message("user", "c")])
        app.ahead.start()
        await asyncio.sleep(0.05)

        async def compact(**_):
            model.log.append("compact")
            return []

        app.session.context.compact = compact
        await app.sessions.compact()
        await asyncio.sleep(0.05)
        await app.close()

    asyncio.run(talk())
    assert model.log == ["load test", "all", "stopped", "compact", "load test", "all", "stopped"]


def test_a_model_that_only_passes_through_here_is_asked_nothing_early(tmp_path):
    model = LocalModel([Turn(text="hi")])
    model.away, model.expected, model.last = True, False, "load test"
    chat(tmp_path, model)
    assert model.log[:2] == ["load test", "hello"]
    assert not model.aheads


def test_the_scripted_server_keeps_its_reply_for_a_whole_request():
    """A reading ahead that is broken off in the middle of its request took the reply of the
    message after it: seen on a slow machine in test_terminal_look.py."""
    with FakeModel([Reply(text="hello")]) as model:
        address = model._server.server_address[:2]
        with socket.create_connection(address) as half:
            half.sendall(b"POST /v1/chat/completions HTTP/1.1\r\ncontent-length: 900\r\n\r\n{")
            half.shutdown(socket.SHUT_WR)
            half.settimeout(5)
            assert half.recv(10) == b""
        assert (len(model.replies), model.answered) == (1, 0)
