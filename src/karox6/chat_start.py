"""``karox`` and ``karox chat``: the screen, the model and the chat app, put together.

A chat opens without a model (the setup list, or ``/bridge``), so its provider and MCP
servers start with the first message (``ChatStart.initialize``)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from karox6 import chat_input, cli_chat, cli_session, tui
from karox6.addresses import own_server
from karox6.chat_features import McpState
from karox6.core.config import SessionConfig
from karox6.core.store import resume_kwargs
from karox6.effort import resolve_effort
from karox6.settings import default_home
from karox6.tui_text import plain_text


async def run_chat(args: argparse.Namespace, splash: Any = None) -> int:
    chat = ChatStart(args, splash)
    try:
        return await chat.run()
    finally:
        await chat.close()


class ChatStart:
    def __init__(self, args: argparse.Namespace, splash: Any) -> None:
        self.args, self.splash = args, splash
        self.home = (args.home or default_home()).expanduser().resolve()
        self.workspace = (args.cwd or Path.cwd()).expanduser().resolve()
        if not self.workspace.is_dir():
            raise ValueError(f"workspace {self.workspace} is not a directory")
        self.asks_for_model = not args.model
        self.app: tui.ChatApp | None = None
        self.mcp_handles: list[Any] | None = None
        self.stashed_key: str | None = None  # the key variable, out of reach of /bridge's tools
        self.summary: str | None = None
        self.color = not args.no_color and chat_input.color_enabled()
        self.encoding = getattr(sys.stdout, "encoding", None)
        self.theme, self.legacy = cli_chat.look(args, self.color)
        self.ui = self._full_screen()
        if self.ui is not None:
            self.read_line, self.read_answer = self.ui.read_line, self.ui.dialogs.answer
            self.read_secret, self.write = self.ui.dialogs.secret, self.ui.write
            return
        if splash is not None:
            splash.close()
        self.read_line, self.read_answer = chat_input.terminal_io(
            self.home / "chat_history",
            workspace=self.workspace,
            home=self.home,
            skills=cli_session.skills_on(args),
        )

        async def read_secret(prompt: str) -> str:
            return await chat_input.secret_reader()(prompt)

        self.read_secret, self.write = read_secret, chat_input.stdout_write

    def _full_screen(self) -> Any:
        """The full-screen interface; None for the plain one, line by line."""
        args = self.args
        is_tty = sys.stdin.isatty() and sys.stdout.isatty()
        if not is_tty or getattr(args, "inline", False):
            return None
        try:
            from karox6.tui_app import FullScreenTui
        except ImportError:
            sys.stderr.write(
                "KaroX: prompt_toolkit is missing, so the chat runs in inline plain mode. "
                "Reinstall KaroX with its dependencies for the full-screen TUI.\n"
            )
            return None
        return FullScreenTui(
            workspace=self.workspace,
            home=self.home,
            history=self.home / "chat_history",
            color=self.color,
            encoding=self.encoding,
            model=args.model or "",
            approval_mode=args.approve_dangerous,
            splash=self.splash,
            theme=self.theme,
            legacy_glyphs=self.legacy,
            skills=cli_session.skills_on(args),
        )

    async def run(self) -> int:
        banner = True
        if self.ui is not None and not self.asks_for_model:
            # The welcome card is part of the very first frame (it used to pop in a frame
            # later), which is also what the start-up frame has already painted.
            self.app = self._make_app()
            self.ui.write(self.app.status.banner())
            banner = False
        async with self.ui if self.ui is not None else contextlib.nullcontext():
            no_model = False
            if self.asks_for_model:
                try:
                    no_model = not await self._choose_model()
                except EOFError:
                    return 2
            app = self.app = self.app or self._make_app()
            if no_model:
                if self.args.api_key_env:
                    self.stashed_key = os.environ.pop(self.args.api_key_env, None)
                app.adopt_model = self.adopt
                if self.ui is not None:
                    self.ui.prefill("/bridge")
            cli_chat.start_update_check(self.args, self.home, app)
            cli_chat.start_catalog_refresh(self.args, self.home, app)
            try:
                return await app.run(banner=banner)
            finally:
                if self.ui is not None:
                    self.summary = app.status.exit_summary()
                with contextlib.suppress(Exception):
                    await app.close()

    async def close(self) -> None:
        try:
            if self.app is not None and self.app.provider is not None:
                await self.app.provider.aclose()
        finally:
            await cli_session.close_mcp(self.mcp_handles or [])
        if self.splash is not None:
            self.splash.close()  # the app never drew: back to the user's screen first
        if self.summary:
            chat_input.stdout_write(self.summary + "\n")

    async def _choose_model(self) -> bool:
        """The setup list. False without a model: the chat opens all the same. /bridge needs
        none (ChatGPT or Claude does the thinking), and /setup adds one later."""
        from karox6.local_models import find_servers
        from karox6.setup import run_setup

        try:
            choice = await run_setup(
                self.read_answer,
                self.read_secret,
                self.write,
                self.home,
                picker=self.ui.dialogs.pick if self.ui is not None else None,
                offer_bridge=True,
                find=find_servers,
            )
        except KeyboardInterrupt:  # Esc in a step after the list
            return False
        if choice is None or choice.bridge_only:
            return False
        self.adopt(choice)
        return True

    def _effort(self) -> tuple[str | None, str | None]:
        args = self.args
        provider = args.provider or cli_session.default_provider(args.model, args.base_url)
        efforts = getattr(args, "model_efforts", {}) or {}
        return resolve_effort(
            args.reasoning_effort, provider, args.model or "", efforts, args.base_url
        )

    def _make_app(self) -> tui.ChatApp:
        args, ui = self.args, self.ui
        effort, note = self._effort()
        if note:
            self.write(note + "\n")
        app = tui.ChatApp(
            config=SessionConfig(
                model=args.model,
                provider_name=args.provider,
                workspace=self.workspace,
                home=self.home,
                context_window=args.context_window,
                context_limit=args.context_limit,
                reasoning_effort=effort,
                effort_chosen=args.reasoning_effort is not None,
                model_efforts=getattr(args, "model_efforts", {}) or {},
                # /skills and /NAME work before the session starts (the first message)
                skills=cli_session.skills_on(args),
            ),
            provider=None,
            read_line=self.read_line,
            read_answer=self.read_answer,
            write=self.write,
            approval_mode=args.approve_dangerous,
            color=self.color,
            encoding=self.encoding,
            read_secret=self.read_secret,
            initialize=self.initialize,
            before_turn=self.check_key,
            display_factory=ui.turn_display if ui is not None else tui.terminal_display,
            columns=ui.columns if ui is not None else lambda: shutil.get_terminal_size().columns,
            snapshots=not args.no_undo,
            prefill=ui.prefill if ui is not None else None,
            theme=self.theme,
            legacy_glyphs=self.legacy,
            write_block=ui.write_block if ui is not None else None,
            live=ui.set_live if ui is not None else None,
            copy_to_clipboard=ui.copying.copy if ui is not None else None,
            effort_base_url=args.base_url,
        )
        if ui is not None:
            ui.attach_app(app)
            app.picker = ui.dialogs.pick
        app.replay_on_start = bool(args.resume)
        app.key_name = getattr(args, "saved_key", None) or ""
        return app

    async def initialize(self, app: tui.ChatApp) -> dict[str, Any]:
        """The session's settings, provider and MCP servers, with the first message."""
        args, before = self.args, app.config
        app.config = cli_session.session_config(args, self.workspace, self.home, stream_deltas=True)
        app.config.chat = True
        app.config.reasoning_effort = before.reasoning_effort
        app.config.effort_chosen = before.effort_chosen
        app.config.model_efforts.update(before.model_efforts)
        session: dict[str, Any] = {}
        if args.resume:
            try:
                session = resume_kwargs(self.home, args.resume, workspace=self.workspace)
            except (ValueError, FileNotFoundError):
                args.resume = None  # said once; the next start is a new session
                raise
        elif args.fork:  # a new session that starts with the saved one's conversation
            app._fork_source = resume_kwargs(self.home, args.fork, workspace=self.workspace)
        if app.provider is None:
            # Drop the key from the environment before starting any MCP server.
            app.provider = cli_session.provider(args)
            app.bridge_agent_args = ["--provider", args.provider, "--model", args.model]
            if args.base_url:
                app.bridge_agent_args += ["--base-url", args.base_url]
            if key := getattr(app.provider, "api_key", None):
                self._give_bridge(app, key)
        if args.fint:  # before an MCP server could inherit its key
            app.fint.choose(args.fint)
            args.fint = None
        if self.mcp_handles is None:
            await self._start_mcp(app)
        return session

    def _give_bridge(self, app: tui.ChatApp, key: str) -> None:
        app.bridge_agent_args += ["--api-key-env", "KAROX_BRIDGE_API_KEY"]
        app.bridge_env = {"KAROX_BRIDGE_API_KEY": key}

    async def _start_mcp(self, app: tui.ChatApp) -> None:
        failures: dict[str, str] = {}

        def warn(message: str) -> None:
            server = getattr(message, "server", None)  # mcp.client.ServerSkipped
            if server is not None:
                failures[server] = str(getattr(message, "reason", ""))
            app.write(plain_text(message))

        app.extra_tools, self.mcp_handles = await cli_session.mcp_tools(
            self.args, self.home, warn=warn
        )
        app.mcp = McpState(
            path=None if self.args.no_mcp else (self.args.mcp_config or self.home / "mcp.json"),
            handles=self.mcp_handles,
            failures=failures,
        )

    async def check_key(self, app: tui.ChatApp) -> None:
        """Ask for the key of a model named on the command line when there is none."""
        if (
            self.asks_for_model
            or getattr(app.provider, "api_key", None)
            or own_server(getattr(app.provider, "base_url", self.args.base_url))
            or not (sys.stdin.isatty() and sys.stdout.isatty())
        ):
            return
        from karox6.credentials import save_key

        app.write("No API key for this model yet.\n")
        try:
            typed = (await app.questions.read_secret("API key (hidden; Enter to skip): ")).strip()
        except EOFError:
            raise asyncio.CancelledError from None
        if typed:
            save_key(self.home, typed, app.key_name)
            app.fint.key_changed(None, typed)
            app.provider.api_key = typed
            self._give_bridge(app, typed)
            app.write("key saved (encrypted for your user); /key changes it\n")

    def adopt(self, choice: Any) -> None:
        """The provider the first message starts (``initialize``): a setup.Choice."""
        args = self.args
        args.provider, args.base_url, args.model = choice.provider, choice.base_url, choice.model
        args.saved_key = choice.name
        if choice.key_env:
            args.api_key_env = choice.key_env
            if choice.key:  # /provider may have taken it; provider() takes it out again
                os.environ[choice.key_env] = choice.key
        elif choice.key or own_server(choice.base_url):
            # What was just typed, or none: not a variable set for another server, which
            # the agent's commands must not see either.
            os.environ.pop(args.api_key_env or "", None)
            args.api_key_env = None
        elif self.stashed_key is not None and args.api_key_env:
            os.environ[args.api_key_env] = self.stashed_key  # _provider() takes it out again
        if self.app is not None:
            # The start worked the effort out for no model at all: again for this one.
            try:
                self.app.config.reasoning_effort, _note = self._effort()
            except ValueError:
                self.app.config.reasoning_effort = None
