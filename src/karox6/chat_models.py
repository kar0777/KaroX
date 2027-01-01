"""``/model``, ``/provider``, ``/key`` and ``/setup``: which model the chat talks to."""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING, Any

from karox6.effort import resolve_effort
from karox6.tui_text import plain_text

if TYPE_CHECKING:
    from karox6.tui import ChatApp

MODELS_SHOWN = 60  # /models lines


def _provider_label(name: str, row: dict[str, Any]) -> str:
    return f"{name}: {row['model']} ({row.get('base_url') or row.get('provider', '')})"


class ModelChoice:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._list: tuple[Any, list[str] | None] | None = None  # server and key, its models
        self._shown: list[str] = []  # what a number in /model picks from
        self._notes: dict[str, str] = {}  # model -> "1M · pictures" (from the list)

    async def key_command(self) -> None:
        chat = self.chat
        from karox6.credentials import save_key

        try:
            key = (
                await chat.questions.read_secret("API key (hidden; Enter keeps the current one): ")
            ).strip()
        except (EOFError, KeyboardInterrupt):
            chat.write("key unchanged\n")
            return
        if not key:
            chat.write("key unchanged\n")
            return
        where = save_key(chat.config.home, key, chat.key_name)
        if hasattr(chat.provider, "api_key"):
            chat.provider.api_key = key
        if chat.bridge_env:
            chat.bridge_env = {name: key for name in chat.bridge_env}
        chat.write(f"key saved (encrypted for your user) in {where}; in use now\n")

    async def first_setup(self) -> None:
        """/setup while the chat has no model: the choice becomes the chat's model."""
        chat = self.chat
        adopt = chat.adopt_model
        try:
            choice = await self._choose()
        except (EOFError, KeyboardInterrupt):
            choice = None
        if choice is None or adopt is None:
            chat.write("still no model: /bridge works without one\n")
            return
        adopt(choice)
        chat.adopt_model = None
        chat.config.model = choice.model
        chat.config.provider_name = choice.provider
        chat.key_name = choice.name
        # Start the session now: the provider takes its key out of the environment
        # before anything else (a /bridge started later) could inherit it.
        try:
            if not (chat.replay_on_start and await chat.sessions.open_resumed()):
                await chat._ensure_session()  # a new session (also when the resume failed)
        except Exception as exc:  # the next task tries again
            chat.write(chat.paint("red", f"could not start with this model: {exc}") + "\n")
            return
        chat.write(f"model: {choice.model}. Type a task to start.\n")

    async def _choose(self) -> Any:
        """The questions of /setup: a setup.Choice, or None. Leaving them raises."""
        chat = self.chat
        from karox6.local_models import find_servers
        from karox6.setup import run_setup

        return await run_setup(
            chat.questions.read_answer,
            chat.questions.read_secret,
            chat.write,
            chat.config.home,
            picker=chat.picker,
            busy=chat.work.busy,
            find=find_servers,
        )

    async def setup(self) -> None:
        try:
            choice = await self._choose()
        except (EOFError, KeyboardInterrupt):
            self.chat.write("setup cancelled\n")
            return
        if choice is None:
            return
        await self.use(choice.provider, choice.base_url, choice.model, choice.key, choice.name)

    async def use(
        self, kind: str, base_url: str, model: str, key: str | None, key_name: str
    ) -> None:
        """Talk to another provider (or model) from the next request on."""
        chat = self.chat
        from karox6.providers import make_provider

        await chat.ahead.close()  # before the connection it uses
        old = chat.provider
        chat.provider = make_provider(kind, base_url=base_url or None, api_key=key)
        chat.session.provider = chat.provider
        switched = kind != chat.config.provider_name or base_url != getattr(
            old, "base_url", base_url
        )
        chat.session.forget_model_state(provider_changed=switched)
        chat.config.model = model
        chat.config.provider_name = kind
        chat.key_name = key_name
        # The bridge agent talks to this provider now (never the old server with the new
        # key, nor the new server with the old one).
        chat.bridge_agent_args = ["--provider", kind, "--model", model]
        if base_url:
            chat.bridge_agent_args += ["--base-url", base_url]
        chat.bridge_env = {}
        if key:
            chat.bridge_agent_args += ["--api-key-env", "KAROX_BRIDGE_API_KEY"]
            chat.bridge_env = {"KAROX_BRIDGE_API_KEY": key}
        with contextlib.suppress(Exception):
            await old.aclose()
        self._check_effort()
        chat.ahead.start()
        chat.write(f"now using {model}\n")

    async def provider_command(self, arg: str) -> None:
        chat = self.chat
        from karox6.credentials import load_key
        from karox6.settings import SettingsError, save_provider, saved_providers

        saved = saved_providers()
        if not arg and chat.picker is not None:
            labels, current = self._provider_choices(saved)
            new = "+ another provider (setup)"
            picked = await chat.picker("Provider", [*labels, new], current)
            if picked is None:
                return
            if picked == new:
                await self.setup()
                return
            arg = labels.get(picked, "")
        if not arg:
            self._list_providers(saved)
            return
        table = saved.get(arg)
        if table is None:
            names = ", ".join(saved) or "none yet"
            line = f"no saved provider {arg!r} (saved: {names})"
            chat.write(chat.paint("yellow", line) + "\n")
            return

        def provider_key() -> tuple[str, str | None]:
            # A profile written by hand has no saved_key: its own name, never the unnamed key
            # (that one belongs to whatever an older setup saved, maybe another server).
            key_name = str(table.get("saved_key") or arg)
            env = table.get("api_key_env")
            key = os.environ.get(env) if isinstance(env, str) and env else None
            return key_name, key or load_key(chat.config.home, key_name)

        key_name, key = provider_key()
        kind = str(table.get("provider") or "openai-chat")
        await self.use(kind, str(table.get("base_url") or ""), str(table["model"]), key, key_name)
        try:
            save_provider(arg, table)  # the next start uses it too
        except SettingsError as exc:
            chat.write(chat.paint("yellow", f"not saved as the default: {exc}") + "\n")
        if key is None:
            chat.write(chat.paint("yellow", "  no key saved for it: /key adds one") + "\n")

    def _provider_choices(
        self, saved: dict[str, dict[str, Any]]
    ) -> tuple[dict[str, str], str | None]:
        labels = {_provider_label(n, row): n for n, row in saved.items()}
        here = getattr(self.chat.provider, "base_url", "")
        current = next((lbl for lbl, n in labels.items() if saved[n].get("base_url") == here), None)
        return labels, current

    def _list_providers(self, saved: dict[str, dict[str, Any]]) -> None:
        chat = self.chat
        if not saved:
            chat.write("no saved providers yet: /setup adds one\n")
            return
        here = getattr(chat.provider, "base_url", "")
        for name, row in saved.items():
            mark = "*" if row.get("base_url") == here else " "
            chat.write(f" {mark} {_provider_label(name, row)}\n")
        chat.write(chat.paint("dim", "  /provider NAME switches; /setup adds one") + "\n")

    async def provider_models(self) -> list[str] | None:
        """The current provider's chat models (cached per server); None when it has no list."""
        chat = self.chat
        from karox6.providers.catalog import CatalogError, fetch

        key = getattr(chat.provider, "api_key", None)
        where = (chat.config.provider_name, getattr(chat.provider, "base_url", None), key)
        if not where[1]:
            return None  # not a server KaroX talks to over HTTP (a scripted test provider)
        if self._list is not None and self._list[0] == where:
            return self._list[1]  # also a failure: asked once per server and key
        found: list[str] | None
        try:
            with chat.work.busy("asking the provider for its models"):
                found, self._notes = await fetch(where[0], where[1], key, chat.config.home)
            # What the list said (window, pictures) is in models.json now: read it again.
            chat.session.reread_model_facts()
        except CatalogError as exc:
            chat.write(chat.paint("yellow", f"no model list: {plain_text(str(exc))}") + "\n")
            found = None
        self._list = (where, found)
        return found

    def _show(self, models: list[str], hint: str) -> None:
        chat = self.chat
        from karox6.providers.catalog import columns

        shown = models[:MODELS_SHOWN]
        width = chat._columns() if chat._columns else 100
        for line in columns(shown, width=width, mark=chat.config.model):
            chat.write(line + "\n")
        more = ""
        if len(models) > len(shown):
            more = f"{len(models) - len(shown)} more (/models TEXT filters); "
        chat.write(chat.paint("dim", f"  {more}{hint}") + "\n")
        self._shown = shown

    async def models_command(self, arg: str) -> None:
        from karox6.providers.catalog import pick

        models = await self.provider_models()
        if models is None:
            return
        if arg:
            chosen, matches = pick(models, arg)
            models = [chosen] if chosen else matches
        if not models:
            self.chat.write(f"no model matches {arg!r}\n")
            return
        self._show(models, "/model NUMBER or NAME switches")

    async def model_command(self, arg: str) -> None:
        chat = self.chat
        from karox6.providers.catalog import pick

        if not arg:
            models = await self.provider_models()
            if models and chat.picker is not None:
                picked = await chat.picker("Model", models, chat.config.model, notes=self._notes)
                if picked is not None:
                    self.switch(picked)
                return
            chat.write(f"model: {chat.config.model}\n")
            chat.write(chat.paint("dim", f"  {chat.session.model().describe()}") + "\n")
            if models:
                self._show(models, "/model NUMBER or NAME (or part of one) switches")
            return
        chosen: str | None = None
        if arg.isdigit() and self._shown and 1 <= int(arg) <= len(self._shown):
            chosen = self._shown[int(arg) - 1]
        else:
            models = await self.provider_models() or []
            found, matches = pick(models, arg) if models and not arg.isdigit() else (None, [])
            if found is None and len(matches) == 1:
                found = matches[0]
            if found is None and len(matches) > 1:
                self._show(matches, "/model NUMBER picks one of these")
                return
            chosen = found or arg
            if found is None and models:
                note = f"  {arg} is not in the provider's list; using it as typed"
                chat.write(chat.paint("yellow", note) + "\n")
        self.switch(chosen)

    def _check_effort(self) -> None:
        """An effort chosen for one model may not exist on the one switched to."""
        chat = self.chat
        effort = chat.config.reasoning_effort if chat.config.effort_chosen else None
        if not effort and chat.config.effort_chosen:
            return
        try:
            chat.config.reasoning_effort, note = resolve_effort(
                effort,
                chat.config.provider_name,
                chat.config.model,
                chat.config.model_efforts,
                getattr(chat.provider, "base_url", None),
            )
        except ValueError as exc:
            chat.config.reasoning_effort = None
            chat.write(chat.paint("yellow", f"{exc}; using the provider default") + "\n")
        else:
            if note:
                chat.write(note + "\n")

    def switch(self, chosen: str) -> None:
        chat = self.chat
        args = chat.bridge_agent_args
        if "--model" in args and args.index("--model") + 1 < len(args):
            args[args.index("--model") + 1] = chosen  # the bridge agent uses it too
        if chosen != chat.config.model:
            chat.config.model = chosen
            chat.session.forget_model_state(provider_changed=False)
            self._check_effort()
            chat.ahead.start()
        chat.write(f"model: {chat.config.model}\n")
        chat.write(chat.paint("dim", f"  {chat.session.model().describe()}") + "\n")
