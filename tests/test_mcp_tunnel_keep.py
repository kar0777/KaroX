"""A published route is kept while the server runs."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from tests.tunnel_kit import TARGET, FakeTailscale, busy, merged

from karox6 import cli_args, cli_mcp
from karox6.mcp.tunnel import open_tailscale


def test_keep_leaves_an_intact_route_alone() -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    before = len(fake.calls)
    assert tunnel.keep() is None
    assert fake.calls[before:] == [["serve", "status", "--json"]]


@pytest.mark.parametrize("public", [True, False])
def test_keep_puts_a_vanished_route_back(public: bool) -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, public=public, exe="ts", run=fake)
    fake.serve = {}  # Tailscale lost it, or someone ran `tailscale serve reset`
    line = tunnel.keep()
    assert line is not None
    assert "put it back" in line
    kind = "funnel" if public else "serve"
    assert fake.calls[-1] == [kind, "--bg", "--yes", "--https=443", TARGET]
    assert tunnel.keep() is None  # in place again
    tunnel.stop()
    assert fake.calls[-1] == [kind, "--https=443", "--set-path=/", TARGET, "off"]


@pytest.mark.parametrize(
    "taken",
    [
        busy(443, "http://127.0.0.1:3000"),  # another program's route
        busy(443, TARGET, funnel=False),  # our target, but someone made it tailnet-only
        {"Foreground": {"sess1": busy(443, TARGET)}},  # a foreground `tailscale funnel`
    ],
)
def test_keep_never_takes_over_a_port_someone_else_uses(taken: dict) -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    fake.serve = taken
    before = len(fake.calls)
    line = tunnel.keep()
    assert line is not None
    assert "serves something else" in line
    assert fake.calls[before:] == [["serve", "status", "--json"]]


def test_keep_says_what_it_could_not_do() -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    fake.serve_status = (1, "failed to connect to local tailscaled")
    before = len(fake.calls)
    line = tunnel.keep()
    assert line is not None
    assert "does not touch them" in line
    assert fake.calls[before:] == [["serve", "status", "--json"]]
    fake.serve_status = None
    fake.serve = {}
    fake.applied = False
    fake.publish = (1, "Funnel not available; to enable: https://login.tailscale.com/f/x")
    line = tunnel.keep()
    assert line is not None
    assert line.startswith("could not put the Tailscale route back: Funnel is not enabled")


def test_keep_does_nothing_once_stopped() -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    tunnel.stop()
    before = len(fake.calls)
    assert tunnel.keep() is None
    assert fake.calls[before:] == []


def test_stop_waits_for_a_keep_in_flight() -> None:
    """A re-apply still running when KaroX stops must not leave the route behind."""
    fake = FakeTailscale()
    publishing, release = threading.Event(), threading.Event()
    slow = False

    def run(argv: list[str], timeout_s: float) -> tuple[int, str]:
        if slow and "--bg" in argv:
            publishing.set()
            release.wait(10)
        return fake(argv, timeout_s)

    tunnel = open_tailscale(8765, exe="ts", run=run)
    slow = True
    fake.serve = {}
    keeping = threading.Thread(target=tunnel.keep)
    keeping.start()
    assert publishing.wait(10)
    stopping = threading.Thread(target=tunnel.stop)
    stopping.start()
    time.sleep(0.1)
    assert stopping.is_alive()  # waits for the keep
    release.set()
    keeping.join(10)
    stopping.join(10)
    assert fake.calls[-1] == ["funnel", "--https=443", "--set-path=/", TARGET, "off"]
    assert fake.serve.get("Web") == {}


def test_the_keeper_prints_each_problem_once(capsys: pytest.CaptureFixture[str]) -> None:
    from karox6.cli_mcp import _keep_tunnel

    class Done(Exception):
        pass

    answers = [None, "a", "a", None, "a", "b", "b"]

    class Fake:
        def keep(self) -> str | None:
            if not answers:
                raise Done
            return answers.pop(0)

    with pytest.raises(Done):
        asyncio.run(_keep_tunnel(Fake(), interval=0))
    assert capsys.readouterr().err.splitlines() == ["karox mcp: a", "karox mcp: a", "karox mcp: b"]


def test_the_server_checks_its_tunnel_in_the_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6.mcp.tunnel import Tunnel

    events: list[str] = []
    checked = asyncio.Event()
    loops: list[asyncio.AbstractEventLoop] = []

    def keep() -> str | None:
        events.append("keep")
        if events.count("keep") == 2:
            loops[0].call_soon_threadsafe(checked.set)
        return None

    tunnel = Tunnel("https://box", True, lambda: events.append("stop"), keep)

    async def fake_open(port: int, host: str, *, public: bool) -> Tunnel:
        return tunnel

    real_keep = cli_mcp._keep_tunnel
    monkeypatch.setattr(cli_mcp, "_open_tunnel", fake_open)
    monkeypatch.setattr(cli_mcp, "_keep_tunnel", lambda t: real_keep(t, interval=0.01))
    # The server drops both from the environment; monkeypatch puts them back afterwards.
    monkeypatch.delenv("KAROX_MCP_TOKEN", raising=False)
    monkeypatch.delenv("KAROX_API_KEY", raising=False)
    flags = ["--direct", "--http", "127.0.0.1:0", "--tunnel", "tailscale", "--no-mcp"]
    args = cli_args.build_parser().parse_args(
        ["mcp", *flags, "--home", str(tmp_path / "home"), "--root", str(tmp_path)]
    )

    async def scenario() -> None:
        loops.append(asyncio.get_running_loop())
        server = asyncio.ensure_future(cli_mcp._mcp_async(args))
        await asyncio.wait_for(checked.wait(), 30)
        server.cancel()
        await asyncio.wait([server])

    asyncio.run(scenario())
    assert events[:2] == ["keep", "keep"]
    assert events.count("stop") == 1  # the route is removed on exit


def test_the_karox_path_comes_back_after_serve_reset() -> None:
    """`tailscale serve reset` empties the whole configuration, the listener on 443 too."""
    fake = FakeTailscale(serve=merged(busy(443, "http://127.0.0.1:3001"), busy(8443, TARGET[:-1])))
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    fake.serve = {}
    assert "put it back" in (tunnel.keep() or "")
