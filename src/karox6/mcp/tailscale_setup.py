"""Getting Tailscale ready before `/bridge` starts: find it, install it, sign in.

The bridge reaches ChatGPT and Claude through Tailscale Funnel. A user without Tailscale
used to get one error line and a download link; now the chat says what Tailscale is for,
offers to install it with the system's package manager (winget on Windows, Homebrew on
macOS) and to sign in, and only then starts the bridge. Where that cannot be done from
the chat (Linux needs sudo; no package manager), it prints the exact commands instead.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from karox6.lifetime import bind_to_karox, join_karox_job
from karox6.mcp.tunnel import Runner, find_tailscale, json_object, run_cli

LOGIN_URL = re.compile(r"https://login\.tailscale\.com/\S+")
DNS_PAGE = "https://login.tailscale.com/admin/dns"
MACHINES_PAGE = "https://login.tailscale.com/admin/machines"
EXPIRES_SOON_DAYS = 14
DOWNLOAD = "https://tailscale.com/download"
INSTALL_TIMEOUT_S = 900.0
SIGN_IN_TIMEOUT_S = 300.0

Write = Callable[[str], None]


@dataclass(frozen=True)
class State:
    kind: str  # "missing" | "stopped" | "signed_out" | "no_dns" | "ready"
    exe: str | None = None
    days_left: int | None = None  # until the sign-in ends; None: it does not, or unknown


def _days_left(me: dict[str, Any]) -> int | None:
    try:
        ends = datetime.fromisoformat(str(me.get("KeyExpiry")))
        return (ends - datetime.now(UTC)).days
    except (ValueError, TypeError):
        return None


def state(run: Runner = run_cli, exe: str | None = None) -> State:
    """Where Tailscale stands on this machine, without changing anything."""
    exe = exe or find_tailscale()
    if not exe:
        return State("missing")
    code, out = run([exe, "status", "--json"], 20)
    status = json_object(out) if code == 0 or out.lstrip().startswith("{") else None
    if status is None:
        return State("stopped", exe)
    backend = str(status.get("BackendState") or "")
    if backend in ("NeedsLogin", "NoState", "NeedsMachineAuth"):
        return State("signed_out", exe)
    if backend != "Running":
        return State("stopped", exe)
    me = status.get("Self")
    if not (isinstance(me, dict) and str(me.get("DNSName") or "").rstrip(".")):
        return State("no_dns", exe)
    return State("ready", exe, _days_left(me))


@dataclass(frozen=True)
class InstallPlan:
    argv: list[str] | None  # what the chat may run; None = the user runs `manual`
    label: str
    manual: str


def install_plan(
    platform: str = sys.platform, which: Callable[[str], str | None] = shutil.which
) -> InstallPlan:
    if platform == "win32" and which("winget"):
        return InstallPlan(
            [
                "winget",
                "install",
                "--id",
                "Tailscale.Tailscale",
                "--exact",
                "--silent",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ],
            "winget (Windows asks for permission once)",
            "winget install --id Tailscale.Tailscale --exact",
        )
    if platform == "darwin" and which("brew"):
        return InstallPlan(
            ["brew", "install", "--cask", "tailscale"], "Homebrew", "brew install --cask tailscale"
        )
    if platform.startswith("linux"):
        return InstallPlan(
            None,
            "",
            "curl -fsSL https://tailscale.com/install.sh | sh\nsudo tailscale up --operator=$USER",
        )
    return InstallPlan(None, "", f"download it from {DOWNLOAD}")


def install(plan: InstallPlan, out: Write) -> bool:
    """Run the plan's installer, showing its last lines; True when Tailscale is there."""
    if not plan.argv:
        return False
    code = _stream(plan.argv, out, INSTALL_TIMEOUT_S)
    if code != 0 and not find_tailscale():
        return False
    deadline = time.monotonic() + 30  # the service starts a moment after the installer
    while time.monotonic() < deadline:
        if find_tailscale():
            return True
        time.sleep(1)
    return find_tailscale() is not None


def sign_in(
    exe: str,
    out: Write,
    *,
    platform: str = sys.platform,
    open_url: Callable[[str], object] = webbrowser.open,
    check: Callable[[], State] = state,
    run: Runner = run_cli,
    timeout: float = SIGN_IN_TIMEOUT_S,
) -> State:
    """Connect and sign in: `tailscale up` prints a login link, which opens in the browser;
    then wait until the machine is on the tailnet (or the time is up)."""
    failed = threading.Event()
    if platform == "darwin" and exe.startswith("/Applications/"):
        # The Mac app owns the connection: open it, the user signs in there.
        subprocess.run(["open", "-a", "Tailscale"], stdin=subprocess.DEVNULL, check=False)
        out("the Tailscale app opened: sign in there")
    else:
        opened: list[str] = []
        said: list[str] = []

        def seen(line: str) -> None:
            found = LOGIN_URL.search(line)
            if found and not opened:
                opened.append(found.group(0))
                out(f"sign in here (opening the browser): {found.group(0)}")
                open_url(found.group(0))
            elif not found:
                said.append(line)

        def connect() -> None:
            if _stream([exe, "up"], seen, timeout) != 0:
                # `up` refuses to run without repeating every setting the user changed; what
                # the app's own "Log in" does leaves the settings alone.
                if "non-default" in " ".join(said) and (link := _login_link(exe, run)):
                    seen(link)
                    return
                failed.set()
                for line in said[-5:]:
                    out(line)

        threading.Thread(target=connect, daemon=True).start()
    deadline = time.monotonic() + timeout
    current = check()
    while current.kind in ("signed_out", "stopped") and time.monotonic() < deadline:
        over = failed.wait(2)  # `tailscale up` ended with an error: nothing to wait for
        current = check()
        if over:
            break
    return current


def _login_link(exe: str, run: Runner, wait_s: float = 20.0) -> str | None:
    run([exe, "debug", "localapi", "POST", "/localapi/v0/login-interactive"], 20)
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        status = json_object(run([exe, "status", "--json"], 20)[1]) or {}
        if link := LOGIN_URL.search(str(status.get("AuthURL"))):
            return link.group(0)
        time.sleep(1)
    return None


def _stream(argv: list[str], out: Write, timeout: float) -> int:
    """Run ``argv`` and pass each output line on; the exit code (-1: did not finish)."""
    joined = join_karox_job()
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        out(f"could not run {argv[0]}: {exc}")
        return -1
    if not joined:
        bind_to_karox(process.pid)
    timer = threading.Timer(timeout, process.kill)
    timer.start()
    try:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.strip()
            if line and not set(line) <= set("-\\|/ .█▒░"):  # spinners and progress bars
                out(line)
        code = process.wait()
    finally:
        fired = not timer.is_alive()  # the timer killed it
        timer.cancel()
    return -1 if fired else code
