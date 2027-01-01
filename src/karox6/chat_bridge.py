"""``/bridge``: ChatGPT or Claude use KaroX on this computer; the chat starts and stops it."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6.tui_text import boxed

if TYPE_CHECKING:
    from karox6.bridge import Bridge
    from karox6.chat_jobs import Job
    from karox6.tui import ChatApp


class ChatBridge:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self.instance: Bridge | None = None  # made on first use
        self._start: asyncio.Future[Any] | None = None  # /bridge, while it starts
        self._model = ""  # the model the running bridge was started with

    @property
    def process(self) -> Bridge:
        from karox6.bridge import Bridge

        if self.instance is None:
            self.instance = Bridge(self.chat.config.home)
        return self.instance

    async def command(self, arg: str) -> None:
        chat = self.chat
        from karox6.bridge import BridgeError

        b = self.process
        if self._start is not None and not self._start.done():
            chat.write("the bridge is starting (see the line above the input)\n")
            return
        if arg == "stop":
            if not b.running():
                chat.write("the bridge is not running\n")
                return
            with chat.work.busy("stopping the bridge"):
                left = await asyncio.to_thread(b.stop)
            route = left or "its Tailscale route is removed"
            chat.write(f"bridge stopped ({route})\n")
            return
        if arg in ("url", "log"):
            self._show(arg)
            return
        if b.running() and b.url:
            if await self.ready():  # Tailscale may have signed out since: nobody gets in then
                self._card()
            return
        if arg not in ("", "direct", "agent"):
            chat.write("usage: /bridge [agent] | /bridge url | /bridge log | /bridge stop\n")
            return
        mode = "agent" if arg == "agent" else "direct"
        if mode == "agent" and not chat.bridge_agent_args:
            chat.write(chat.paint("red", "agent mode needs the chat's provider settings") + "\n")
            return
        if not await self.ready():
            return
        started = asyncio.ensure_future(
            asyncio.to_thread(
                b.start,
                mode=mode,
                root=Path(chat.config.workspace).resolve(),  # also with no session yet
                agent_args=list(chat.bridge_agent_args),  # not the list /model edits
                # Only the agent bridge talks to a model: a direct one must not hand the
                # key to the tools ChatGPT runs.
                env=chat.bridge_env if mode == "agent" else {},
            )
        )
        self._start = started
        self._model = chat.config.model  # what its agent mode runs

        async def wait(_job: Job) -> None:
            try:
                await asyncio.shield(started)  # a quit waits for it in close()
            except (BridgeError, OSError) as exc:
                chat.work.say(chat.paint("red", str(exc)) + "\n")
                return
            self._card()

        chat.work.background("starting the bridge (Tailscale Funnel)", wait)

    def _show(self, what: str) -> None:
        """``/bridge url`` and ``/bridge log``."""
        chat, b = self.chat, self.process
        if not b.running():
            chat.write("the bridge is not running: /bridge starts it\n")
        elif what == "url":
            chat.write(
                "Secret link for clients set to 'No authentication' (anyone with it can "
                "use KaroX here):\n  " + chat.paint("cyan", b.url or "") + "\n"
            )
        else:
            notes = b.activity()
            chat.write(
                "\n".join(f"  {n}" for n in notes) + "\n" if notes else "  no requests yet\n"
            )

    async def ready(self) -> bool:
        """Before the bridge is shown or started: install Tailscale and sign in, with the
        user's yes."""
        chat = self.chat
        from karox6.mcp import tailscale_setup as ts

        loop = asyncio.get_running_loop()

        def out(line: str) -> None:  # from worker threads
            loop.call_soon_threadsafe(chat.write, chat.paint("dim", "  " + line) + "\n")

        async def yes(question: str) -> bool:
            try:
                answer = await chat.questions.read_answer(question + " [Y/n] ")
            except (EOFError, KeyboardInterrupt):
                return False
            return answer.strip().lower() in ("", "y", "yes", "д", "да")

        with chat.work.busy("checking Tailscale"):
            current = await asyncio.to_thread(ts.state)
        if current.kind == "missing":
            plan = ts.install_plan()
            chat.write(
                "\n" + chat.paint("bold", "The bridge needs Tailscale") + "\n"
                "  Tailscale (free) gives this computer an HTTPS address, so ChatGPT and Claude\n"
                "  can reach KaroX. The address only answers while the bridge runs, and every\n"
                "  client must be approved with a code shown here.\n"
            )
            if plan.argv is None:
                chat.write("  Install it, sign in, then type /bridge again:\n")
                for line in plan.manual.splitlines():
                    chat.write("    " + chat.paint("cyan", line) + "\n")
                return False
            if not await yes(f"Install Tailscale now with {plan.label}?"):
                chat.write(f"  Later: {chat.paint('cyan', plan.manual)}, then /bridge\n")
                return False
            chat.write(chat.paint("dim", "installing Tailscale...") + "\n")
            with chat.work.busy("installing Tailscale"):
                installed = await asyncio.to_thread(ts.install, plan, out)
            if not installed:
                chat.write(
                    chat.paint("red", "Tailscale did not install.")
                    + f" Try by hand: {chat.paint('cyan', plan.manual)} ({ts.DOWNLOAD})\n"
                )
                return False
            chat.write(chat.paint("green", "Tailscale is installed") + "\n")
            current = await asyncio.to_thread(ts.state)
        if current.kind in ("signed_out", "stopped") and current.exe:
            chat.write(
                "\nTailscale needs you to sign in once (Google, Microsoft, GitHub or Apple "
                "account; free for personal use).\n"
            )
            if not await yes("Sign in now?"):
                chat.write("  Later: open the Tailscale app and sign in, then /bridge\n")
                return False
            with chat.work.busy("waiting for the Tailscale sign-in in the browser"):
                current = await asyncio.to_thread(ts.sign_in, current.exe, out)
            if current.kind in ("signed_out", "stopped"):
                chat.write(
                    chat.paint("red", "Not signed in yet.")
                    + " Finish signing in in the browser or the Tailscale app, then /bridge\n"
                )
                return False
            chat.write(chat.paint("green", "Tailscale is connected") + "\n")
        if current.kind == "no_dns":
            chat.write(
                chat.paint("yellow", "One setting is left in Tailscale:")
                + f" open {chat.paint('cyan', ts.DNS_PAGE)}, turn on MagicDNS and"
                " HTTPS Certificates, then /bridge\n"
            )
            return False
        left = current.days_left
        if left is not None and left < ts.EXPIRES_SOON_DAYS:
            chat.write(
                chat.paint("yellow", f"Tailscale signs this computer out in {left} days;")
                + " nobody reaches the bridge then. To prevent it: "
                + f"{chat.paint('cyan', ts.MACHINES_PAGE)} > this computer > Disable key expiry\n"
            )
        return current.kind == "ready"

    def _card(self) -> None:
        chat = self.chat
        b = self.process
        pin = b.pin or ""
        pin = f"{pin[:4]}-{pin[4:]}" if len(pin) == 8 else pin
        how = (
            "ChatGPT's model uses KaroX tools"
            if b.mode == "direct"
            else (f"tasks go to {self._model or chat.config.model}")
        )
        rows: list[tuple[str, str]] = [
            (
                "",
                chat.paint("green", chat.glyph["tool"] + " online")
                + f"  {b.where} · {b.mode} ({how})",
            ),
            ("", ""),
            ("URL", chat.paint("cyan", b.oauth_url or "")),
            ("Auth", "OAuth"),
            ("Code", chat.paint("bold", pin) + chat.paint("dim", "  type it on the KaroX page")),
            ("", ""),
            ("ChatGPT", "Settings > Apps > Advanced: Developer mode > Create app:"),
            ("", "paste the URL, choose OAuth, Create; approve with the code"),
            ("Claude", "Settings > Connectors > Add custom connector: the URL"),
            ("", ""),
            ("Project", str(b.root)),
            ("", chat.paint("dim", "/bridge url secret no-auth link · /bridge log · /bridge stop")),
        ]
        chat.work.say(boxed("KaroX bridge", rows, chat.glyph.get("box", "ascii") == "fancy") + "\n")

    async def close(self, grace_s: float) -> None:
        """Stop it with the chat, together with its Tailscale route."""
        start = self._start
        if start is not None and not start.done():
            # A moment to come up; a start that hangs (no Tailscale URL) is stopped
            # below instead of holding the quit for its whole timeout.
            await asyncio.wait({start}, timeout=grace_s)
        if self.instance is not None and self.instance.running():
            self.chat.write("stopping the bridge...\n")
            await asyncio.to_thread(self.instance.stop)
        if start is not None:  # its process is gone: the start ends at once now
            with contextlib.suppress(Exception):
                await start
