"""Commands of the chat: /help, /clear, /cost, /status, /compact."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from tests.scripted import Turn
from tests.tui_kit import FakeTerm, make_app

from karox6.core.messages import Message, Price, Usage
from karox6.providers.base import ProviderError


def test_grouped_help_and_reasoning_args(tmp_path):
    term = FakeTerm(["/help", "/reasoning show", "/reasoning hide", "/quit"])
    app, _ = make_app(tmp_path, [], term)
    asyncio.run(app.run())

    for heading in (
        "Session",
        "Workspace & Context",
        "Model & Setup",
        "Tools & Bridge",
        "Input & Shortcuts",
    ):
        assert heading in term.text
    for cmd in ("/clear", "/cost", "/compact", "@path", "Ctrl+R", "Alt+Enter", "Esc or Ctrl+C"):
        assert cmd in term.text
    assert "reasoning shown\n" in term.text
    assert "reasoning hidden\n" in term.text
    assert app.show_reasoning is False


def test_clear_keeps_session_while_new_resets(tmp_path):
    term = FakeTerm(["hello", "/clear", "/new", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text="hi back")], term)

    async def run():
        await app.turn("hello")
        sid_before = app.session.session_id
        msgs_before = list(app.session.messages)
        await app.commands.run("/clear")
        assert app.session.session_id == sid_before
        assert app.session.messages == msgs_before
        assert "\x1b[2J\x1b[H" in term.text
        assert f"session {sid_before} kept (2 messages)" in term.text

        await app.commands.run("/new")
        assert app.session.session_id != sid_before
        assert app.session.messages == []

    asyncio.run(run())


def test_cost_and_status_show_cached_tokens_context_and_price(tmp_path):
    turn = Turn(
        text="answer",
        usage=Usage(input_tokens=1200, cached_tokens=500, output_tokens=300, reasoning_tokens=80),
    )
    term = FakeTerm(["hi", "/status", "/cost", "/quit"])
    app, _ = make_app(
        tmp_path, [turn], term, config_kwargs={"price": Price(input=2.0, output=10.0, cached=0.5)}
    )
    asyncio.run(app.run())

    assert "1200 in (500 cached) / 300 out" in term.text
    assert "context    " in term.text
    assert "requests   1" in term.text
    assert "1,200 (500 cached)" in term.text
    assert "300 (80 reasoning)" in term.text
    assert "1,500 tokens" in term.text
    assert "cost       $0.0046" in term.text

    # Without pricing configured, /cost explains how to configure it.
    term2 = FakeTerm(["/cost", "/quit"])
    app2, _ = make_app(tmp_path, [], term2)
    asyncio.run(app2.run())
    assert "not configured" in term2.text


def test_compact_command_wires_core_compaction_and_handles_errors(tmp_path):
    # Too short to compact.
    term_short = FakeTerm(["/compact", "/quit"])
    app_short, _ = make_app(tmp_path, [], term_short)
    asyncio.run(app_short.run())
    assert "nothing to compact yet" in term_short.text

    # Multi-turn history gets compacted via Session.compact().
    history = [
        Message("user", "task one"),
        Message("assistant", "step one " * 40),
        Message("user", "task two"),
        Message("assistant", "step two " * 40),
    ]
    term = FakeTerm(["/compact the API of parse()", "/quit"])
    app, provider = make_app(
        tmp_path,
        [Turn(text="## Primary Request and Intent\n- summary")],
        term,
        session_kwargs={"messages": history},
    )
    asyncio.run(app.run())
    assert "compacting context..." in term.text
    assert "context compacted (summary):" in term.text
    assert any(m.meta.get("kind") == "compaction" for m in app.session.messages)
    asked = provider.requests[-1].messages[-1].content
    assert asked.endswith("the API of parse()")  # what the user wants kept

    # Provider errors during /compact are displayed cleanly.
    term_err = FakeTerm(["/compact", "/quit"])
    app_err, _ = make_app(
        tmp_path,
        [Turn(error=ProviderError("bad_request", "service rejected"))],
        term_err,
        session_kwargs={"messages": list(history)},
    )
    asyncio.run(app_err.run())
    assert "compaction failed: bad_request: service rejected" in term_err.text


def test_a_server_started_in_a_chat_goes_on_until_the_chat_ends(tmp_path):
    serve = f'"{Path(sys.executable).as_posix()}" -c "import time; time.sleep(60)"'
    term = FakeTerm(["start the server", "/new", "is it up?", "/quit"])
    app, _ = make_app(
        tmp_path,
        [
            Turn(calls=[("bash", {"command": serve, "run_in_background": True})]),
            Turn(text="started"),
            Turn(text="yes"),
        ],
        term,
        config_kwargs={"chat": True},
    )
    alive = []
    turn = app.turn

    async def watched(text):
        out = await turn(text)
        alive.append(len(app.session.jobs.running()))
        return out

    app.turn = watched
    assert asyncio.run(app.run()) == 0
    assert alive == [1, 1]  # after the turn that started it, and in the next session
    assert app.session.jobs.running() == []  # the chat has ended
    assert term.text.count("still running in the background: 1 (") == 1


def test_mcp_login_signs_in_beside_the_chat(tmp_path, monkeypatch):
    from karox6.mcp import signin

    home = tmp_path / "home"
    home.mkdir()
    servers = '"web": {"url": "https://${HOST_X}/mcp"}, "here": {"command": "x"}'
    (home / "mcp.json").write_text(f'{{"mcpServers": {{{servers}}}}}')
    monkeypatch.setenv("HOST_X", "tools.test")
    asked = []

    async def sign_in(url, home, *, client_spec, say):
        asked.append((url, client_spec))
        say("sign in here: https://x")
        if len(asked) > 1:
            raise signin.SignInError("nobody signed in")

    monkeypatch.setattr(signin, "sign_in", sign_in)
    lines = ["/mcp login here", "/mcp login web", "/mcp logout web", "/mcp login web"]
    term = FakeTerm(lines)
    app, _ = make_app(tmp_path, [], term)

    async def go():
        for line in lines:
            await app.commands.run(line)
            await asyncio.gather(*app.work.tasks)

    asyncio.run(go())
    assert "no MCP server with a url named here; there are: web" in term.text
    assert asked == [("https://tools.test/mcp", {})] * 2
    assert "signed in to web; its tools are there after a restart" in term.text
    assert "web: was not signed in" in term.text
    assert "signing in to web: nobody signed in" in term.text
