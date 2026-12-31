import asyncio
import sys
import textwrap

import pytest
from tests.scripted import ScriptedProvider

from karox6.bridge import Bridge, BridgeError
from karox6.core.session import SessionConfig
from karox6.tui import ChatApp

URL = "https://box.tailnet.ts.net:8443/mcp/tok123"


def stand_in(tmp_path, body):
    """A fake `karox` whose `mcp` prints what the real server prints (args go to argv.txt)."""
    script = tmp_path / "fake_karox.py"
    script.write_text(
        "import sys, time\n"
        f"open({str(tmp_path / 'argv.txt')!r}, 'w').write(' '.join(sys.argv[1:]))\n"
        + textwrap.dedent(body),
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


def test_bridge_starts_reports_the_connector_url_and_stops(tmp_path):
    bridge = Bridge(tmp_path / "home")
    bridge.launcher = stand_in(
        tmp_path,
        f"""
        print("KaroX MCP (Streamable HTTP) on http://127.0.0.1:5000/mcp", file=sys.stderr)
        print("  Connector URL (public internet, Tailscale): {URL}", file=sys.stderr, flush=True)
        time.sleep(60)
        """,
    )
    assert bridge.start(mode="direct", root=tmp_path) == URL
    assert bridge.running()
    assert bridge.where == "public internet, Tailscale"
    argv = (tmp_path / "argv.txt").read_text(encoding="utf-8").split()
    assert argv[:1] == ["mcp"]
    assert "--direct" in argv
    assert "--supervise" in argv
    assert argv[argv.index("--tunnel") + 1] == "tailscale"
    bridge.stop()
    assert not bridge.running()
    assert bridge.url is None


def test_bridge_that_fails_to_start_shows_why(tmp_path):
    bridge = Bridge(tmp_path / "home")
    bridge.launcher = stand_in(
        tmp_path,
        """
        print("karox mcp: tailscale is not installed", file=sys.stderr)
        sys.exit(2)
        """,
    )
    with pytest.raises(BridgeError, match="tailscale is not installed"):
        bridge.start(mode="agent", root=tmp_path, agent_args=["--model", "m"])
    assert not bridge.running()
    assert "--model m" in (tmp_path / "argv.txt").read_text(encoding="utf-8")


def test_chat_bridge_command_shows_the_card_and_stops_on_exit(tmp_path):
    out: list[str] = []
    lines = iter(["/bridge", "/bridge", "/bridge url", "/quit"])

    async def read_line(_prompt):
        # The bridge starts beside the chat: a person reads its card before going on.
        await asyncio.gather(*app._job_tasks)
        return next(lines)

    app = ChatApp(
        config=SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home"),
        provider=ScriptedProvider([]),
        read_line=read_line,
        write=out.append,
    )
    oauth_url = URL.rsplit("/", 1)[0]
    app.bridge.process.launcher = stand_in(
        tmp_path,
        f"""
        print("  Connector URL (public internet, Tailscale): {URL}", file=sys.stderr)
        print("  OAuth URL: {oauth_url}", file=sys.stderr)
        print("  Approval code: ABCDEFGH", file=sys.stderr, flush=True)
        time.sleep(60)
        """,
    )

    async def ready():  # not the real Tailscale of the machine running the tests
        return True

    app.bridge.ready = ready
    asyncio.run(app.run())
    text = "".join(out)
    assert text.count(oauth_url + " ") == 2  # the card: on start, then again
    assert text.count("ABCD-EFGH") == 2
    assert text.count(URL) == 1  # the secret link only on /bridge url
    assert "stopping the bridge" in text
    assert not app.bridge.process.running()


def test_a_quit_stops_a_bridge_that_never_comes_up(tmp_path):
    """No Tailscale URL ever: the start would wait START_TIMEOUT_S (2 minutes). A quit
    meanwhile stops it at once instead of waiting that out."""
    import time

    out: list[str] = []
    lines = iter(["/bridge", "/quit"])

    async def read_line(_prompt):
        return next(lines)

    app = ChatApp(
        config=SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home"),
        provider=ScriptedProvider([]),
        read_line=read_line,
        write=out.append,
    )
    app.bridge.process.launcher = stand_in(tmp_path, "time.sleep(60)")

    async def ready():
        return True

    app.bridge.ready = ready
    began = time.monotonic()
    asyncio.run(app.run())
    assert time.monotonic() - began < 30
    assert not app.bridge.process.running()
    assert "stopping the bridge" in "".join(out)


def test_two_chats_do_not_read_each_others_bridge_log(tmp_path, monkeypatch):
    import karox6.bridge as module

    first = Bridge(tmp_path / "home")
    monkeypatch.setattr(module.os, "getpid", lambda: 4242)
    second = Bridge(tmp_path / "home")
    assert first.log_path != second.log_path


def test_status_does_not_show_the_bridge_token(tmp_path):
    said: list[str] = []

    class Running:
        mode, url = "agent", URL

        def running(self):
            return True

        def stop(self):
            pass

    async def read_line(_prompt):
        if not hasattr(app, "asked"):
            app.asked = True
            app.bridge.instance = Running()
            return "/status"
        return "/quit"

    app = ChatApp(
        config=SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home"),
        provider=ScriptedProvider([]),
        read_line=read_line,
        write=said.append,
    )
    asyncio.run(app.run())
    text = "".join(said)
    assert "box.tailnet.ts.net" in text
    assert "tok123" not in text


def test_a_route_that_stays_is_told_when_the_bridge_stops(tmp_path):
    bridge = Bridge(tmp_path / "home")
    bridge.launcher = stand_in(
        tmp_path,
        f"""
        print("karox mcp: the Tailscale route x may still be there", file=sys.stderr)
        print("  Connector URL (public internet, Tailscale): {URL}", file=sys.stderr, flush=True)
        time.sleep(60)
        """,
    )
    bridge.start(mode="direct", root=tmp_path)
    assert "may still be there" in bridge.stop()
    assert not bridge.log_path.exists()
