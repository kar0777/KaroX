"""``/update`` and the note that a newer KaroX is there."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from karox6 import update_process
from karox6.tui_text import _plain_text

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
        chat = self.chat
        from karox6 import update

        if self.running:
            chat.write("an update is already running (see the line above the input)\n")
            return
        if arg not in ("", "check", "force"):
            chat.write(
                chat.paint("red", f"unknown /update argument {arg!r}")
                + chat.paint("dim", " — /update, /update check or /update force")
                + "\n"
            )
            return
        source = self.source or update.Source.from_settings()
        self.running = True
        label = "checking for updates" if arg == "check" else "updating KaroX"
        update_process.arm()  # before it is scheduled: a quit right after it still aborts it
        chat.work.background(label, lambda job: self._run(job, source, arg))
        if chat.work.on_jobs is not None:  # else busy() has said it in plain text
            chat.write(chat.paint("dim", f"{label}... (the chat stays free meanwhile)") + "\n")

    async def _run(self, job: Job, source: Any, arg: str) -> None:
        chat = self.chat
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
            # close() calls update_process.abort() to kill the clone/pip it is sitting inside.
            pool = ThreadPoolExecutor(1, thread_name_prefix="karox6-update")
            try:
                result = await loop.run_in_executor(
                    pool,
                    lambda: update.run_update(
                        source, out, force=arg == "force", check_only=arg == "check", armed=True
                    ),
                )
            finally:
                # A quit cancels this wait: the thread ends once abort() has killed
                # its git/pip, and the event loop never blocks on it meanwhile.
                pool.shutdown(wait=False)
        except update_process.UpdateError as exc:
            # The steps it got through say where it stopped.
            tail = "".join(chat.paint("dim", f"  {line}") + "\n" for line in steps[-6:])
            chat.work.say(
                tail
                + chat.paint("red", f"{chat.glyph['fail']} update failed: {_plain_text(str(exc))}")
                + "\n"
            )
            return
        finally:
            self.running = False
        lines = update.describe(result)
        color = "green" if result.status in ("updated", "current") else "yellow"
        text = chat.paint(color, lines[0]) + "\n"
        text += "".join(chat.paint("dim", line) + "\n" for line in lines[1:])
        if result.status == "updated":
            self.note = ""
            text += (
                chat.paint("bold", f"restart KaroX to use {_plain_text(result.new_version)}")
                + chat.paint("dim", " (/quit, then karox; --continue resumes this session)")
                + "\n"
            )
        elif result.status == "available":
            text += chat.paint("dim", "/update installs it") + "\n"
        chat.work.say(text)

    def notice(self, version: str) -> None:
        """The background check found a newer version: one line, never during a turn."""
        chat = self.chat
        version = _plain_text(version)  # parsed out of the remote repo's __init__.py
        self.note = version
        if not chat.work.turn_running:
            chat.write(chat.paint("cyan", f"version {version} is available: /update") + "\n")
