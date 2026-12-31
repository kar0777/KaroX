"""``/model``, ``/provider``, ``/key`` and ``/setup``: which model the chat talks to."""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING, Any

from karox6.effort import resolve_effort
from karox6.tui_text import _plain_text

if TYPE_CHECKING:
    from karox6.tui import ChatApp

MODELS_SHOWN = 60  # /models lines


class ModelChoice:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._list: tuple[Any, list[str] | None] | None = None  # server and key, its models
        self._shown: list[str] = []  # what a number in /model picks from
        self._notes: dict[str, str] = {}  # model -> "1M · pictures" (from the list)

    async def key_command(self) -> None:
        from karox6.credentials import save_key

        try:
            key = (
                await self.chat.questions.read_secret(
                    "API key (hidden; Enter keeps the current one): "
                )
            ).strip()
        except (EOFError, KeyboardInterrupt):
            self.chat.write("key unchanged\n")
            return
        if not key:
            self.chat.write("key unchanged\n")
            return
        where = save_key(self.chat.config.home, key, self.chat.key_name)
        if hasattr(self.chat.provider, "api_key"):
            self.chat.provider.api_key = key
        if self.chat.bridge_env:
            self.chat.bridge_env = {name: key for name in self.chat.bridge_env}
        self.chat.write(f"key saved (encrypted for your user) in {where}; in use now\n")

    async def first_setup(self) -> None:
        """/setup while the chat has no model: the choice becomes the chat's model."""
        adopt = self.chat.adopt_model
        try:
            choice = await self._choose()
        except (EOFError, KeyboardInterrupt):
            choice = None
        if choice is None or adopt is None:
            self.chat.write("still no model: /bridge works without one\n")
            return
        adopt(choice)
        self.chat.adopt_model = None
        self.chat.config.model = choice.model
        self.chat.config.provider_name = choice.provider
        self.chat.key_name = choice.name
        # Start the session now: the provider takes its key out of the environment
        # before anything else (a /bridge started later) could inherit it.
        try:
            if not (self.chat.replay_on_start and await self.chat._open_resumed()):
                await self.chat._ensure_session()  # a new session (also when the resume failed)
        except Exception as exc:  # the next task tries again
            self.chat.write(
                self.chat.paint("red", f"could not start with this model: {exc}") + "\n"
            )
            return
        self.chat.write(f"model: {choice.model}. Type a task to start.\n")

    async def _choose(self) -> Any:
        """The questions of /setup: a setup.Choice, or None. Leaving them raises."""
        from karox6.setup import run_setup

        return await run_setup(
            self.chat.questions.read_answer,
            self.chat.questions.read_secret,
            self.chat.write,
            self.chat.config.home,
            picker=self.chat.picker,
            busy=self.chat.busy,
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
        from karox6.providers import make_provider

        old = self.chat.provider
        self.chat.provider = make_provider(kind, base_url=base_url or None, api_key=key)
        self.chat.session.provider = self.chat.provider
        switched = kind != self.chat.config.provider_name or base_url != getattr(
            old, "base_url", base_url
        )
        self.chat.session.forget_model_state(provider_changed=switched)
        self.chat.config.model = model
        self.chat.config.provider_name = kind
        self.chat.key_name = key_name
        # The bridge agent talks to this provider now (never the old server with the new
        # key, nor the new server with the old one).
        self.chat.bridge_agent_args = ["--provider", kind, "--model", model]
        if base_url:
            self.chat.bridge_agent_args += ["--base-url", base_url]
        self.chat.bridge_env = {}
        if key:
            self.chat.bridge_agent_args += ["--api-key-env", "KAROX_BRIDGE_API_KEY"]
            self.chat.bridge_env = {"KAROX_BRIDGE_API_KEY": key}
        with contextlib.suppress(Exception):
            await old.aclose()
        self._check_effort()
        self.chat.write(f"now using {model}\n")

    async def provider_command(self, arg: str) -> None:
        from karox6.credentials import load_key
        from karox6.settings import SettingsError, save_provider, saved_providers

        saved = saved_providers()
        if not arg and self.chat.picker is not None:
            labels = {
                f"{n}: {t['model']} ({t.get('base_url') or t.get('provider', '')})": n
                for n, t in saved.items()
            }
            new = "+ another provider (setup)"
            here = getattr(self.chat.provider, "base_url", "")
            current = next(
                (lbl for lbl, n in labels.items() if saved[n].get("base_url") == here), None
            )
            picked = await self.chat.picker("Provider", [*labels, new], current)
            if picked is None:
                return
            if picked == new:
                await self.setup()
                return
            arg = labels.get(picked, "")
        if not arg:
            if not saved:
                self.chat.write("no saved providers yet: /setup adds one\n")
                return
            here = getattr(self.chat.provider, "base_url", "")
            for name, row in saved.items():
                mark = "*" if row.get("base_url") == here else " "
                where = row.get("base_url") or row.get("provider", "")
                self.chat.write(f" {mark} {name}: {row['model']} ({where})\n")
            self.chat.write(
                self.chat.paint("dim", "  /provider NAME switches; /setup adds one") + "\n"
            )
            return
        table = saved.get(arg)
        if table is None:
            names = ", ".join(saved) or "none yet"
            line = f"no saved provider {arg!r} (saved: {names})"
            self.chat.write(self.chat.paint("yellow", line) + "\n")
            return
        # A profile written by hand has no saved_key: its own name, never the unnamed key
        # (that one belongs to whatever an older setup saved, maybe another server).
        key_name = str(table.get("saved_key") or arg)
        env = table.get("api_key_env")
        key = os.environ.get(env) if isinstance(env, str) and env else None
        key = key or load_key(self.chat.config.home, key_name)
        kind = str(table.get("provider") or "openai-chat")
        await self.use(kind, str(table.get("base_url") or ""), str(table["model"]), key, key_name)
        try:
            save_provider(arg, table)  # the next start uses it too
        except SettingsError as exc:
            self.chat.write(self.chat.paint("yellow", f"not saved as the default: {exc}") + "\n")
        if key is None:
            self.chat.write(
                self.chat.paint("yellow", "  no key saved for it: /key adds one") + "\n"
            )

    async def provider_models(self) -> list[str] | None:
        """The current provider's chat models (cached per server); None when it has no list."""
        from karox6.providers.catalog import CatalogError, fetch

        key = getattr(self.chat.provider, "api_key", None)
        where = (self.chat.config.provider_name, getattr(self.chat.provider, "base_url", None), key)
        if not where[1]:
            return None  # not a server KaroX talks to over HTTP (a scripted test provider)
        if self._list is not None and self._list[0] == where:
            return self._list[1]  # also a failure: asked once per server and key
        found: list[str] | None
        try:
            with self.chat.busy("asking the provider for its models"):
                found, self._notes = await fetch(where[0], where[1], key, self.chat.config.home)
            # What the list said (window, pictures) is in models.json now: read it again.
            self.chat.session.reread_model_facts()
        except CatalogError as exc:
            self.chat.write(
                self.chat.paint("yellow", f"no model list: {_plain_text(str(exc))}") + "\n"
            )
            found = None
        self._list = (where, found)
        return found

    def _show(self, models: list[str], hint: str) -> None:
        from karox6.providers.catalog import columns

        shown = models[:MODELS_SHOWN]
        width = self.chat._columns() if self.chat._columns else 100
        for line in columns(shown, width=width, mark=self.chat.config.model):
            self.chat.write(line + "\n")
        more = ""
        if len(models) > len(shown):
            more = f"{len(models) - len(shown)} more (/models TEXT filters); "
        self.chat.write(self.chat.paint("dim", f"  {more}{hint}") + "\n")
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
        from karox6.providers.catalog import pick

        if not arg:
            models = await self.provider_models()
            if models and self.chat.picker is not None:
                picked = await self.chat.picker(
                    "Model", models, self.chat.config.model, notes=self._notes
                )
                if picked is not None:
                    self.switch(picked)
                return
            self.chat.write(f"model: {self.chat.config.model}\n")
            self.chat.write(
                self.chat.paint("dim", f"  {self.chat.session.model().describe()}") + "\n"
            )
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
                self.chat.write(self.chat.paint("yellow", note) + "\n")
        self.switch(chosen)

    def _check_effort(self) -> None:
        """An effort chosen for one model may not exist on the one switched to."""
        effort = self.chat.config.reasoning_effort if self.chat.config.effort_chosen else None
        if not effort and self.chat.config.effort_chosen:
            return
        try:
            self.chat.config.reasoning_effort, note = resolve_effort(
                effort,
                self.chat.config.provider_name,
                self.chat.config.model,
                self.chat.config.model_efforts,
                getattr(self.chat.provider, "base_url", None),
            )
        except ValueError as exc:
            self.chat.config.reasoning_effort = None
            self.chat.write(self.chat.paint("yellow", f"{exc}; using the provider default") + "\n")
        else:
            if note:
                self.chat.write(note + "\n")

    def switch(self, chosen: str) -> None:
        args = self.chat.bridge_agent_args
        if "--model" in args and args.index("--model") + 1 < len(args):
            args[args.index("--model") + 1] = chosen  # the bridge agent uses it too
        if chosen != self.chat.config.model:
            self.chat.config.model = chosen
            self.chat.session.forget_model_state(provider_changed=False)
            self._check_effort()
        self.chat.write(f"model: {self.chat.config.model}\n")
        self.chat.write(self.chat.paint("dim", f"  {self.chat.session.model().describe()}") + "\n")
