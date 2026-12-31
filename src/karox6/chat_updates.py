"""``/update`` and the note that a newer KaroX is there."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from karox6.tui_text import (
    _plain_text,
)

if TYPE_CHECKING:
    from karox6.chat_jobs import Job
    from karox6.tui import ChatApp


class Updates:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self.source: Any = None  # karox6.update.Source (None: the default)
        self.note = ""  # "6.0.0.dev41" when the background check found it
        self.running = False

    async def command(self, arg: str) -> None:
        """/update: what `karox update` does, beside the chat. Its steps show on the
        activity line; the outcome is written when it is done."""
        from karox6 import update

        if self.running:
            self.chat.write("an update is already running (see the line above the input)\n")
            return
        if arg not in ("", "check", "force"):
            self.chat.write(
                self.chat.paint("red", f"unknown /update argument {arg!r}")
                + self.chat.paint("dim", " — /update, /update check or /update force")
                + "\n"
            )
            return
        source = self.source or update.Source.from_settings()
        self.running = True
        label = "checking for updates" if arg == "check" else "updating KaroX"
        update.arm()  # before it is scheduled: a quit right after it still aborts it
        self.chat.background(label, lambda job: self._run(job, source, arg))
        if self.chat.on_jobs is not None:  # else busy() has said it in plain text
            self.chat.write(
                self.chat.paint("dim", f"{label}... (the chat stays free meanwhile)") + "\n"
            )

    async def _run(self, job: Job, source: Any, arg: str) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from karox6 import update

        loop = asyncio.get_running_loop()
        steps: list[str] = []

        def out(line: str) -> None:
            # Updater lines carry remote bytes (commit subjects, git/pip stderr): strip
            # terminal controls so a hostile repo cannot write CSI/OSC into the chat.
            text = " ".join(_plain_text(line).split())
            steps.append(text)
            if text:
                loop.call_soon_threadsafe(setattr, job, "phase", f"{job.label}: {text}")

        try:
            # Its own one-thread pool: run_update is minutes of subprocess work and
            # asyncio.to_thread's threads are non-daemon, so a quit would hang on them.
            # close() calls update.abort() to kill the clone/pip it is sitting inside.
            pool = ThreadPoolExecutor(1, thread_name_prefix="karox6-update")
            try:
                result = await loop.run_in_executor(
                    pool,
                    lambda: update.run_update(
                        source,
                        out,
                        force=arg == "force",
                        check_only=arg == "check",
                        armed=True,
                    ),
                )
            finally:
                # A quit cancels this wait: the thread ends once abort() has killed
                # its git/pip, and the event loop never blocks on it meanwhile.
                pool.shutdown(wait=False)
        except update.UpdateError as exc:
            # The steps it got through say where it stopped.
            tail = "".join(self.chat.paint("dim", f"  {line}") + "\n" for line in steps[-6:])
            self.chat.say(
                tail
                + self.chat.paint(
                    "red", f"{self.chat.glyph['fail']} update failed: {_plain_text(str(exc))}"
                )
                + "\n"
            )
            return
        finally:
            self.running = False
        lines = update.describe(result)
        color = "green" if result.status in ("updated", "current") else "yellow"
        text = self.chat.paint(color, lines[0]) + "\n"
        text += "".join(self.chat.paint("dim", line) + "\n" for line in lines[1:])
        if result.status == "updated":
            self.note = ""
            text += (
                self.chat.paint("bold", f"restart KaroX to use {_plain_text(result.new_version)}")
                + self.chat.paint("dim", " (/quit, then karox; --continue resumes this session)")
                + "\n"
            )
        elif result.status == "available":
            text += self.chat.paint("dim", "/update installs it") + "\n"
        self.chat.say(text)

    def notice(self, version: str) -> None:
        """The background check found a newer version: one line, never during a turn."""
        version = _plain_text(version)  # parsed out of the remote repo's __init__.py
        self.note = version
        if not self.chat._turn_running:
            self.chat.write(
                self.chat.paint("cyan", f"version {version} is available: /update") + "\n"
            )
