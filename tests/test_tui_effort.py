"""The effort setting and switching models in a chat."""

from __future__ import annotations

import asyncio

from tests.scripted import ScriptedProvider, Turn
from tests.tui_kit import FakeTerm, make_app

from karox6 import chat_input, cli, cli_session
from karox6.core.config import SessionConfig
from karox6.tui import ChatApp


def run_chat_with_effort(tmp_path, monkeypatch, lines, *extra_args):

    provider = ScriptedProvider([Turn(text="reply")])
    typed = iter(lines)

    async def read(prompt):
        return next(typed)

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(chat_input, "terminal_io", lambda history, **kwargs: (read, read))
    monkeypatch.setattr(cli_session, "provider", lambda args: provider)
    code = cli.main(
        [
            "chat",
            "--model",
            "deepseek-chat",
            "--home",
            str(tmp_path),
            "--cwd",
            str(tmp_path),
            "--no-undo",
            "--no-mcp",
            *extra_args,
        ]
    )
    return code, provider


def test_chat_startup_effort_is_mapped_and_the_note_is_shown(tmp_path, monkeypatch, capsys):
    code, provider = run_chat_with_effort(
        tmp_path, monkeypatch, ("task", "/quit"), "--effort", "medium"
    )
    assert code == 0
    assert provider.requests[0].reasoning_effort == "high"
    assert provider.requests[0].effort_is_canonical is True
    assert "medium -> high (DeepSeek supports low, high, max)" in capsys.readouterr().out


def test_chat_rejects_an_invalid_startup_effort_before_the_prompt(tmp_path, monkeypatch, capsys):
    code, provider = run_chat_with_effort(tmp_path, monkeypatch, ("/quit",), "--effort", "bogus")
    assert code == 2
    assert provider.requests == []
    err = capsys.readouterr().err
    assert "reasoning effort 'bogus' is not supported" in err
    assert "supported universal levels" in err


def test_effort_command_before_the_first_message_survives_initialization(
    tmp_path, monkeypatch, capsys
):
    code, provider = run_chat_with_effort(
        tmp_path, monkeypatch, ("/effort medium", "task", "/quit")
    )
    assert code == 0
    assert [r.reasoning_effort for r in provider.requests] == ["high"]
    out = capsys.readouterr().out
    assert "medium -> high (DeepSeek supports low, high, max)" in out
    assert "reasoning effort: high" in out


def test_effort_command_changes_the_next_request(tmp_path):
    lines = ["/effort", "/effort high", "first", "/effort max", "/effort off", "second", "/quit"]
    term = FakeTerm(lines)
    app, provider = make_app(tmp_path, [Turn(text="one"), Turn(text="two")], term)
    app.config.model_efforts["test"] = ("low", "medium", "high", "xhigh")
    asyncio.run(app.run())
    assert [r.reasoning_effort for r in provider.requests] == ["high", None]
    assert "reasoning effort: provider default" in term.text
    assert "allowed: low · medium · high · xhigh" in term.text
    assert "reasoning effort: high" in term.text
    assert "reasoning effort 'max' is not supported" in term.text
    assert "off uses the provider default" in term.text
    assert app.status.snapshot().effort == ""


def test_effort_command_maps_deepseek_aliases_and_sends_none(tmp_path):
    lines = [
        "/effort",
        "/effort medium",
        "first",
        "/effort none",
        "second",
        "/effort bogus",
        "/effort off",
        "third",
        "/quit",
    ]
    term = FakeTerm(lines)
    app, provider = make_app(
        tmp_path, [Turn(text="one"), Turn(text="two"), Turn(text="three")], term
    )
    app.config.model = "deepseek-chat"
    asyncio.run(app.run())
    assert [r.reasoning_effort for r in provider.requests] == ["high", "none", None]
    assert "native levels: low · high · max" in term.text
    assert "medium -> high (DeepSeek supports low, high, max)" in term.text
    assert "reasoning effort: high" in term.text
    assert "reasoning effort: none" in term.text
    assert "reasoning effort 'bogus' is not supported" in term.text
    assert "supported universal levels" in term.text


def test_effort_unknown_for_the_model_is_accepted_with_a_hint(tmp_path):
    term = FakeTerm(["/effort cosmic", "first", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="one")], term)
    asyncio.run(app.run())
    assert provider.requests[0].reasoning_effort == "cosmic"
    assert "reasoning effort: cosmic" in term.text
    assert "allowed: unknown for this provider/model" in term.text
    assert "values are sent as typed" in term.text


def test_switching_to_a_model_without_that_effort_uses_the_provider_default(tmp_path):
    term = FakeTerm(["/effort high", "/model other", "first", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="one")], term)
    app.config.model_efforts.update({"test": ("low", "high"), "other": ("low",)})
    asyncio.run(app.run())
    assert provider.requests[0].reasoning_effort is None
    assert "reasoning effort 'high' is not supported by other" in term.text
    assert "using the provider default" in term.text


def test_switching_to_deepseek_canonicalizes_a_known_alias(tmp_path):
    term = FakeTerm(["/effort medium", "/model deepseek-chat", "first", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="one")], term)
    asyncio.run(app.run())
    assert provider.requests[0].reasoning_effort == "high"
    assert "medium -> high (DeepSeek supports low, high, max)" in term.text


def test_deepseek_none_does_not_follow_a_switch_to_a_model_without_it(tmp_path):
    term = FakeTerm(["/effort none", "/model other", "first", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="one")], term)
    app.config.model = "deepseek-chat"
    asyncio.run(app.run())
    assert provider.requests[0].reasoning_effort is None


def test_switching_provider_moves_the_bridge_agent_with_its_key(tmp_path):
    term = FakeTerm(["/quit"])
    old = ["--provider", "openai-chat", "--model", "test", "--base-url", "http://a.test/v1"]
    app, _ = make_app(
        tmp_path,
        [],
        term,
        bridge_agent_args=[*old, "--api-key-env", "KAROX_BRIDGE_API_KEY"],
        bridge_env={"KAROX_BRIDGE_API_KEY": "sk-a"},
    )
    assert asyncio.run(app.run()) == 0
    asyncio.run(app.models.use("anthropic", "https://b.test", "claude-x", "sk-b", "b"))
    assert app.bridge_agent_args == [
        "--provider",
        "anthropic",
        "--model",
        "claude-x",
        "--base-url",
        "https://b.test",
        "--api-key-env",
        "KAROX_BRIDGE_API_KEY",
    ]
    assert app.bridge_env == {"KAROX_BRIDGE_API_KEY": "sk-b"}
    asyncio.run(app.models.use("openai-chat", "http://local.test/v1", "q", None, "local"))
    assert "--api-key-env" not in app.bridge_agent_args
    assert app.bridge_env == {}  # no key goes to a server that was given none
    app.models.switch("q2")
    assert app.bridge_agent_args[3] == "q2"


def test_only_the_agent_bridge_gets_the_models_key(tmp_path):
    from karox6.bridge import BridgeError

    term = FakeTerm(["/quit"])
    app, _ = make_app(
        tmp_path,
        [],
        term,
        bridge_agent_args=["--model", "test", "--api-key-env", "KAROX_BRIDGE_API_KEY"],
        bridge_env={"KAROX_BRIDGE_API_KEY": "sk-a"},
    )
    started: list[dict] = []

    class Bridge:
        url = None

        def running(self):
            return False

        def start(self, **kw):
            started.append(kw)
            raise BridgeError("not in a test")

    async def ready():
        return True

    app.bridge.instance = Bridge()
    app.bridge.ready = ready

    async def both():
        await app.bridge.command("")  # direct: ChatGPT's model runs the tools
        await asyncio.gather(*app.work.tasks)  # it starts beside the chat
        await app.bridge.command("agent")
        await asyncio.gather(*app.work.tasks)

    asyncio.run(both())
    assert [(kw["mode"], kw["env"]) for kw in started] == [
        ("direct", {}),
        ("agent", {"KAROX_BRIDGE_API_KEY": "sk-a"}),
    ]
    assert term.text.count("not in a test") == 2  # its failure is said in the chat


def test_the_default_effort_follows_the_model_but_a_choice_stays(tmp_path):
    for first, expected in (([], ["high", None]), (["/effort off"], [None, None])):
        lines = [*first, "/model glm-5.3-flash", "one", "/model claude-opus-5-6", "two", "/quit"]
        term = FakeTerm(lines)
        home = tmp_path / str(len(first))
        home.mkdir()
        app, provider = make_app(home, [Turn(text="1"), Turn(text="2")], term)
        app.config.effort_chosen = False
        asyncio.run(app.run())
        assert [r.reasoning_effort for r in provider.requests] == expected


def test_before_the_first_message_the_effort_is_checked_for_the_address_given(tmp_path):
    term = FakeTerm(["/effort banana", "/effort none"])
    config = SessionConfig(
        model="meta-llama/llama-4", workspace=tmp_path, provider_name="openai-chat"
    )
    app = ChatApp(
        config=config,
        provider=None,
        read_line=term.read_line,
        write=term.write,
        effort_base_url="https://openrouter.ai/api/v1",
    )
    assert asyncio.run(app.run()) == 0
    assert "'banana' is not supported" in term.text
    assert app.config.reasoning_effort == "none"
