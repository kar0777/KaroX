import json
from datetime import UTC, datetime, timedelta

from karox6.mcp import tailscale_setup as ts


def runner(code, payload):
    def run(argv, timeout):
        assert argv[1:] == ["status", "--json"]
        return code, payload if isinstance(payload, str) else json.dumps(payload)

    return run


def test_state_kinds():
    assert ts.state(exe=None, run=runner(0, {})).kind in (
        "missing",
        "ready",
        "stopped",
        "signed_out",
        "no_dns",
    )
    ok = {"BackendState": "Running", "Self": {"DNSName": "pc.tail1.ts.net."}}
    assert ts.state(runner(0, ok), exe="ts").kind == "ready"
    assert ts.state(runner(1, {"BackendState": "NeedsLogin"}), exe="ts").kind == "signed_out"
    assert ts.state(runner(0, {"BackendState": "Stopped"}), exe="ts").kind == "stopped"
    assert ts.state(runner(1, "failed to connect to local tailscaled"), exe="ts").kind == "stopped"
    no_dns = {"BackendState": "Running", "Self": {"DNSName": ""}}
    assert ts.state(runner(0, no_dns), exe="ts").kind == "no_dns"


def test_state_missing(monkeypatch):
    monkeypatch.setattr(ts, "find_tailscale", lambda: None)
    assert ts.state().kind == "missing"


def test_install_plans():
    have = {"winget", "brew"}.__contains__

    def which(name):
        return f"/bin/{name}" if have(name) else None

    win = ts.install_plan("win32", which)
    assert win.argv
    assert win.argv[:4] == ["winget", "install", "--id", "Tailscale.Tailscale"]
    mac = ts.install_plan("darwin", which)
    assert mac.argv == ["brew", "install", "--cask", "tailscale"]
    linux = ts.install_plan("linux", which)
    assert linux.argv is None
    assert "install.sh" in linux.manual
    assert "--operator" in linux.manual
    bare = ts.install_plan("win32", lambda name: None)
    assert bare.argv is None
    assert ts.DOWNLOAD in bare.manual


def test_sign_in_opens_the_login_link_and_waits(monkeypatch):
    lines = []
    opened = []
    states = iter([ts.State("signed_out", "ts"), ts.State("ready", "ts")])

    def fake_stream(argv, out, timeout):
        assert argv == ["ts", "up"]
        out("To authenticate, visit:")
        out("\thttps://login.tailscale.com/a/abc123")
        out("https://login.tailscale.com/a/abc123")  # repeated: opened once
        return 0

    monkeypatch.setattr(ts, "_stream", fake_stream)
    monkeypatch.setattr(ts.time, "sleep", lambda s: None)
    result = ts.sign_in(
        "ts",
        lines.append,
        platform="win32",
        open_url=opened.append,
        check=lambda: next(states),
        timeout=5,
    )
    assert result.kind == "ready"
    assert opened == ["https://login.tailscale.com/a/abc123"]
    assert any("abc123" in line for line in lines)


def test_sign_in_gives_up_after_the_timeout(monkeypatch):
    monkeypatch.setattr(ts, "_stream", lambda argv, out, timeout: 0)
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(ts.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ts.time, "sleep", lambda s: None)
    result = ts.sign_in(
        "ts",
        print,
        platform="win32",
        open_url=print,
        check=lambda: ts.State("signed_out", "ts"),
        timeout=30,
    )
    assert result.kind == "signed_out"


def test_stream_passes_lines_and_skips_spinners(tmp_path):
    import sys

    seen = []
    code = ts._stream(
        [sys.executable, "-c", "print('one'); print('|'); print('  '); print('two')"],
        seen.append,
        30,
    )
    assert code == 0
    assert seen == ["one", "two"]


def test_install_without_a_command_does_nothing():
    assert ts.install(ts.InstallPlan(None, "", "x"), print) is False


def test_sign_in_says_why_it_failed_instead_of_waiting(monkeypatch):
    def stream(argv, out, timeout):
        out("access denied: use sudo or --operator")
        return 1

    monkeypatch.setattr(ts, "_stream", stream)
    monkeypatch.setattr(ts.time, "sleep", lambda s: None)
    lines = []
    result = ts.sign_in(
        "ts",
        lines.append,
        platform="linux",
        open_url=print,
        check=lambda: ts.State("signed_out", "ts"),
        timeout=20,
    )
    assert result.kind == "signed_out"
    assert lines == ["access denied: use sudo or --operator"]


def test_state_says_when_the_sign_in_ends():
    def left(expiry):
        me = {"DNSName": "pc.tail1.ts.net.", "KeyExpiry": expiry}
        return ts.state(runner(0, {"BackendState": "Running", "Self": me}), exe="ts").days_left

    soon = datetime.now(UTC) + timedelta(days=3, hours=1)
    assert left(soon.strftime("%Y-%m-%dT%H:%M:%SZ")) == 3
    assert left(None) is None  # key expiry is turned off
    assert left("soon") is None


def test_sign_in_with_changed_settings_asks_as_the_app_does(monkeypatch):
    """`tailscale up` refused: "requires mentioning all non-default flags"."""
    calls, opened = [], []
    signed_in = iter([False, False, True])

    def stream(argv, out, timeout):
        out("Error: changing settings via 'tailscale up' requires mentioning all")
        out("non-default flags. To proceed, either re-run your command with --reset or")
        return 1

    def run(argv, timeout):
        calls.append(argv[1:])
        return 0, json.dumps({"AuthURL": "https://login.tailscale.com/a/abc"})

    monkeypatch.setattr(ts, "_stream", stream)
    result = ts.sign_in(
        "ts",
        print,
        platform="win32",
        open_url=opened.append,
        check=lambda: ts.State("ready" if next(signed_in) else "signed_out", "ts"),
        run=run,
        timeout=20,
    )
    assert result.kind == "ready"
    assert opened == ["https://login.tailscale.com/a/abc"]
    assert calls[0][-1] == "/localapi/v0/login-interactive"
