from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from karox6 import cli_args, cli_mcp
from karox6.cli import main
from karox6.mcp.tunnel import TIMED_OUT, TunnelError, free_port, open_tailscale

HOST = "box.tail1234.ts.net"
TARGET = "http://127.0.0.1:8765"
SIGN_IN = {
    f"/.well-known/{name}/karox6": {"Proxy": f"{TARGET}/.well-known/{name}"}
    for name in ("oauth-authorization-server", "oauth-protected-resource", "openid-configuration")
}


class FakeTailscale:
    """Answers the tailscale CLI calls open_tailscale makes and records them."""

    def __init__(
        self,
        *,
        state: str = "Running",
        dns: str = HOST + ".",
        serve: dict | None = None,
        publish: tuple[int, str] = (0, ""),
        serve_status: tuple[int, str] | None = None,
        applied: bool = True,
    ) -> None:
        self.state = state
        self.dns = dns
        self.serve = serve or {}
        self.publish = publish
        self.serve_status = serve_status
        self.applied = applied  # a publish that timed out may still have been applied
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout_s: float) -> tuple[int, str]:
        args = argv[1:]
        self.calls.append(args)
        if args == ["status", "--json"]:
            return 0, json.dumps({"BackendState": self.state, "Self": {"DNSName": self.dns}})
        if args == ["serve", "status", "--json"]:
            return self.serve_status or (0, json.dumps(self.serve))
        port = int(next(a for a in args if a.startswith("--https="))[8:])
        path = next((a[11:] for a in args if a.startswith("--set-path=")), "/")
        key = f"{HOST}:{port}"
        handlers = self.serve.get("Web", {}).get(key, {}).get("Handlers", {})
        if path != "/":  # one path on a listener: the other routes stay
            if args[-1] == "off":
                handlers.pop(path, None)
            elif self.applied:
                handlers[path] = {"Proxy": args[-1]}
            return (0, "") if args[-1] == "off" else self.publish
        if args[-1] == "off":
            for part in ("TCP", "Web", "AllowFunnel"):
                self.serve.get(part, {}).pop(str(port), None)
                self.serve.get(part, {}).pop(f"{HOST}:{port}", None)
            return 0, ""
        if self.applied:
            route = busy(port, args[-1], funnel=args[0] == "funnel")
            self.serve = merged(self.serve, route)
        return self.publish


def busy(port: int, target: str, *, funnel: bool = True) -> dict:
    key = f"{HOST}:{port}"
    return {
        "TCP": {str(port): {"HTTPS": True}},
        "Web": {key: {"Handlers": {"/": {"Proxy": target}}}},
        "AllowFunnel": {key: True} if funnel else {},
    }


def merged(*configs: dict) -> dict:
    out: dict = {"TCP": {}, "Web": {}, "AllowFunnel": {}}
    for config in configs:
        for part, section in out.items():
            section.update(config.get(part, {}))
    return out


def test_funnel_on_the_first_free_port_and_stop_removes_only_it() -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    assert tunnel.url == f"https://{HOST}"
    assert tunnel.public
    assert fake.calls[-1] == ["funnel", "--bg", "--yes", "--https=443", TARGET]
    tunnel.stop()
    assert fake.calls[-1] == ["funnel", "--https=443", "--set-path=/", TARGET, "off"]


def test_a_site_on_443_gets_a_karox_path_beside_it() -> None:
    """Another site serves the root of 443 (hosted connectors reach only 443): KaroX adds
    /karox6 there, keeps it while it runs and removes only that path."""
    site = {"/": {"Proxy": "http://127.0.0.1:3001"}}
    fake = FakeTailscale(serve=merged(busy(443, "http://127.0.0.1:3001"), busy(8443, TARGET[:-1])))
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    assert tunnel.url == f"https://{HOST}/karox6"
    added = ["funnel", "--bg", "--yes", "--https=443", "--set-path=/karox6", TARGET]
    assert added in fake.calls
    routes = fake.serve["Web"][f"{HOST}:443"]["Handlers"]
    assert routes == {**site, "/karox6": {"Proxy": TARGET}, **SIGN_IN}
    before = len(fake.calls)
    assert tunnel.keep() is None  # intact: nothing re-published
    assert len(fake.calls) == before + 1
    del routes["/karox6"]  # vanished (tailscale restarted): put back
    assert "put it back" in (tunnel.keep() or "")
    assert routes["/karox6"] == {"Proxy": TARGET}
    tunnel.stop()
    offs = [c for c in fake.calls if c[-1] == "off"]
    assert offs[-1] == ["funnel", "--https=443", "--set-path=/karox6", TARGET, "off"]
    assert len(offs) == 1 + len(SIGN_IN)
    assert routes == site  # the site's own route untouched


def test_the_sign_in_of_a_karox_path_is_found_at_the_root_of_the_host() -> None:
    """Claude read https://host/karox6 as the sign-in server, asked the root of the host for
    its metadata (RFC 8414), got the 502 of the other site and could not register."""
    fake = FakeTailscale(serve=busy(443, "http://127.0.0.1:3001"))
    routes = fake.serve["Web"][f"{HOST}:443"]["Handlers"]
    theirs = "/.well-known/openid-configuration/karox6"
    routes[theirs] = {"Proxy": "http://127.0.0.1:3001/x"}
    stale = "/.well-known/oauth-protected-resource/karox6"
    routes[stale] = {"Proxy": "http://127.0.0.1:6306/.well-known/oauth-protected-resource"}
    tunnel = open_tailscale(8765, exe="ts", run=fake, alive=lambda t: ":3001" in t)
    first = "/.well-known/oauth-authorization-server/karox6"
    assert routes[first] == SIGN_IN[first]
    assert routes[stale] == SIGN_IN[stale]  # left by a KaroX that died
    assert routes[theirs] == {"Proxy": "http://127.0.0.1:3001/x"}  # someone's: left alone
    del routes[first]
    assert tunnel.keep() is None
    assert routes[first] == SIGN_IN[first]
    tunnel.stop()
    assert set(routes) == {"/", theirs}


def test_443_that_is_no_web_listener_is_left_alone() -> None:
    """Raw TCP on 443, or a private listener when the bridge is public: next free port."""
    tcp = {"TCP": {"443": {"TCPForward": "127.0.0.1:22"}}}
    assert (
        open_tailscale(8765, exe="ts", run=FakeTailscale(serve=tcp)).url == f"https://{HOST}:8443"
    )
    private = busy(443, "http://127.0.0.1:3001", funnel=False)
    tunnel = open_tailscale(8765, exe="ts", run=FakeTailscale(serve=private))
    assert tunnel.url == f"https://{HOST}:8443"
    taken = busy(443, "http://127.0.0.1:3001")
    taken["Web"][f"{HOST}:443"]["Handlers"]["/karox6"] = {"Proxy": "http://127.0.0.1:1"}
    fake = FakeTailscale(serve=taken)
    tunnel = open_tailscale(8765, exe="ts", run=fake, alive=lambda _t: True)
    assert tunnel.url == f"https://{HOST}:8443"  # someone serves /karox6: left alone


def test_a_karox_path_left_by_a_dead_karox_is_taken_back() -> None:
    """Each start binds a new local port, so a KaroX that died left /karox6 pointing at a
    port nobody listens on: the next start takes the path back and the URL stays put."""
    stale = busy(443, "http://127.0.0.1:3001")
    stale["Web"][f"{HOST}:443"]["Handlers"]["/karox6"] = {"Proxy": "http://127.0.0.1:6306"}
    asked: list[str] = []

    def dead(target: str) -> bool:
        asked.append(target)
        return False

    fake = FakeTailscale(serve=stale)
    tunnel = open_tailscale(8765, exe="ts", run=fake, alive=dead)
    assert tunnel.url == f"https://{HOST}/karox6"
    assert asked == ["http://127.0.0.1:6306"]
    routes = fake.serve["Web"][f"{HOST}:443"]["Handlers"]
    assert routes["/karox6"] == {"Proxy": TARGET}
    assert routes["/"] == {"Proxy": "http://127.0.0.1:3001"}  # the site stays


def test_loopback_alive_probes_only_this_machine() -> None:
    import socket

    from karox6.mcp.tunnel import loopback_alive

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert loopback_alive(f"http://127.0.0.1:{port}")
    assert not loopback_alive(f"http://127.0.0.1:{port}")
    assert loopback_alive("http://10.0.0.5:80")  # not ours to judge


def test_a_route_left_by_a_killed_karox_is_reused() -> None:
    fake = FakeTailscale(serve=busy(443, TARGET))
    assert open_tailscale(8765, exe="ts", run=fake).url == f"https://{HOST}"


def test_serve_stays_in_the_tailnet() -> None:
    fake = FakeTailscale(serve=busy(443, TARGET, funnel=True))  # public: not ours to reuse
    tunnel = open_tailscale(8765, public=False, exe="ts", run=fake)
    assert not tunnel.public
    assert tunnel.url == f"https://{HOST}:8443"
    assert fake.calls[-1] == ["serve", "--bg", "--yes", "--https=8443", TARGET]


def test_no_free_port() -> None:
    config = merged(*(busy(p, "http://127.0.0.1:1") for p in (443, 8443, 10000)))
    assert free_port(config, HOST, TARGET, public=True) is None
    with pytest.raises(TunnelError, match="already"):
        open_tailscale(8765, exe="ts", run=FakeTailscale(serve=config), mount="")
    # with a path allowed (the default), the 443 listener still takes one
    tunnel = open_tailscale(8765, exe="ts", run=FakeTailscale(serve=config))
    assert tunnel.url == f"https://{HOST}/karox6"


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        (FakeTailscale(state="NeedsLogin"), "not connected"),
        (FakeTailscale(state="NoState"), "not connected"),
        (FakeTailscale(dns=""), "MagicDNS"),
        (
            FakeTailscale(
                publish=(1, "Funnel not available; to enable: https://login.tailscale.com/f/x")
            ),
            "Open https://login.tailscale.com/f/x",
        ),
        (FakeTailscale(publish=(TIMED_OUT, "")), "did not finish"),
    ],
)
def test_failures_say_what_to_do(fake: FakeTailscale, message: str) -> None:
    with pytest.raises(TunnelError, match=message.replace(".", r"\.").replace("?", r"\?")):
        open_tailscale(8765, exe="ts", run=fake)


def test_tailscale_not_answering() -> None:
    def down(argv: list[str], timeout_s: float) -> tuple[int, str]:
        return 1, "failed to connect to local tailscaled"

    with pytest.raises(TunnelError, match="Tailscale app"):
        open_tailscale(8765, exe="ts", run=down)


def test_tunnel_needs_http(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["mcp", "--model", "m", "--tunnel", "tailscale", "--no-mcp"])
    assert code == 2
    assert "--tunnel needs --http" in capsys.readouterr().err


@pytest.mark.parametrize("answer", [(1, "connection refused"), (TIMED_OUT, ""), (0, "not json")])
def test_routes_that_cannot_be_read_are_not_touched(answer: tuple[int, str]) -> None:
    """Another program's route on 443 must not be replaced because the read failed."""
    fake = FakeTailscale(serve=busy(443, "http://127.0.0.1:9000"), serve_status=answer)
    with pytest.raises(TunnelError, match="does not touch them"):
        open_tailscale(8765, exe="ts", run=fake)
    assert not any(c[0] in ("funnel", "serve") and c[1] != "status" for c in fake.calls)


def test_an_empty_config_is_free() -> None:
    fake = FakeTailscale(serve_status=(0, "{}"))
    assert open_tailscale(8765, exe="ts", run=fake).url == f"https://{HOST}"


def test_ports_of_a_foreground_funnel_are_skipped() -> None:
    config = {"Foreground": {"sess1": busy(443, TARGET)}}  # even one routing to our target
    assert free_port(config, HOST, TARGET, public=True) == 8443


def test_stop_leaves_a_route_someone_replaced() -> None:
    fake = FakeTailscale()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    fake.serve = busy(443, "http://127.0.0.1:3000")  # `tailscale funnel --bg 3000` meanwhile
    tunnel.stop()
    assert not [c for c in fake.calls if c[-1] == "off"]


@pytest.mark.parametrize("applied", [True, False])
def test_a_publish_that_timed_out_is_undone_if_it_was_applied(applied: bool) -> None:
    fake = FakeTailscale(publish=(TIMED_OUT, ""), applied=applied)
    with pytest.raises(TunnelError, match="did not finish"):
        open_tailscale(8765, exe="ts", run=fake)
    offs = [c for c in fake.calls if c[-1] == "off"]
    assert offs == ([["funnel", "--https=443", "--set-path=/", TARGET, "off"]] if applied else [])


def test_the_target_follows_the_bound_address() -> None:
    fake = FakeTailscale()
    open_tailscale(8765, local_host="100.64.0.7", exe="ts", run=fake)
    assert fake.calls[-1][-1] == "http://100.64.0.7:8765"
    open_tailscale(8766, local_host="0.0.0.0", exe="ts", run=fake)
    assert "http://127.0.0.1:8766" in [call[-1] for call in fake.calls]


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


def test_a_route_that_could_not_be_removed_is_told() -> None:
    fake = FakeTailscale()
    broken: list[str] = []

    def run(argv: list[str], timeout_s: float) -> tuple[int, str]:
        return (1, "no") if broken and argv[-1] == broken[0] else fake(argv, timeout_s)

    for failing in ("--json", "off"):  # its routes cannot be read; it refuses to remove one
        broken.clear()
        tunnel = open_tailscale(8765, exe="ts", run=run)
        broken.append(failing)
        assert "may still be there" in str(tunnel.stop())
    broken.clear()
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    assert tunnel.stop() is None
    tunnel = open_tailscale(8765, exe="ts", run=fake)
    port = next(iter(fake.serve["TCP"]))
    fake.serve["Web"][f"{HOST}:{port}"]["Handlers"]["/mine"] = {"Proxy": "http://127.0.0.1:1"}
    assert "may still be there" in str(tunnel.stop())  # `off` would remove /mine as well
