"""``/mcp``: the servers and signing in to one."""

from __future__ import annotations

from typing import TYPE_CHECKING

from karox6.chat_features import mcp_report
from karox6.tui_text import _plain_text

if TYPE_CHECKING:
    from karox6.chat_jobs import Job
    from karox6.tui import ChatApp


class McpCommand:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat

    def command(self, arg: str) -> None:
        chat = self.chat
        verb, _, server = arg.partition(" ")
        if verb in ("login", "logout") and server.strip():
            self._sign_in(server.strip(), out=verb == "logout")
        else:
            chat.write(mcp_report(chat.mcp, chat.paint, chat.glyph, arg))

    def _sign_in(self, name: str, *, out: bool) -> None:
        """``/mcp login SERVER``: the browser signs in while the chat goes on."""
        chat = self.chat
        from karox6 import plugins
        from karox6.mcp import signin
        from karox6.mcp.client import configured_servers
        from karox6.mcp.connection import McpClientError
        from karox6.mcp.launch import expand_vars, server_url

        home = chat.config.home
        path = chat.mcp.path if chat.mcp is not None else home / "mcp.json"
        servers = {**plugins.mcp_servers(home, warn=lambda _text: None)}
        servers |= configured_servers(path) if path is not None else {}
        spec = servers.get(name) or {}
        if not spec.get("url"):
            known = ", ".join(n for n, s in servers.items() if s.get("url")) or "none"
            chat.write(f"no MCP server with a url named {_plain_text(name)}; there are: {known}\n")
            return
        try:
            url = server_url(spec)
            client = {
                key: expand_vars(value) if isinstance(value, str) else value
                for key, value in (spec.get("oauth") or {}).items()
            }
        except McpClientError as exc:
            chat.write(chat.paint("red", str(exc)) + "\n")
            return
        if out:
            gone = signin.forget_grant(home, url)
            chat.write(f"{name}: {'signed out' if gone else 'was not signed in'}\n")
            return

        async def work(_job: Job) -> None:
            await signin.sign_in(
                url,
                home,
                client_spec=client,
                say=lambda line: chat.work.say(_plain_text(line) + "\n"),
            )
            done = chat.paint("green", f"{chat.glyph['ok']} signed in to {name}")
            chat.work.say(f"{done}; its tools are there after a restart of the chat\n")

        chat.work.background(f"signing in to {name}", work)
