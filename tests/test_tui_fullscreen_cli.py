"""When the command line opens the full screen."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Coroutine
from pathlib import Path
from types import TracebackType

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from tests.fullscreen_kit import ScreenOutput, eventually
from tests.scripted import ScriptedProvider, Turn

from karox6 import cli, cli_chat, cli_session, tui_app
from karox6.tui_app import FullScreenTui


def _install_cli_timeout(monkeypatch: pytest.MonkeyPatch, timeout: float = 15.0) -> None:
    orig_run_async = cli_chat.run_async

    def timed_run_async[T](coro: Coroutine[object, object, T], *args: object) -> T:
        return orig_run_async(asyncio.wait_for(coro, timeout=timeout), *args)

    monkeypatch.setattr(cli_chat, "run_async", timed_run_async)


def test_cli_fullscreen_default_prints_exit_summary_after_leaving_alt_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import chat_input

    ws = tmp_path / "ws"
    ws.mkdir()
    out = ScreenOutput()
    normal_stdout: list[str] = []
    alt_state_when_summary_printed: list[bool] = []

    def capture_stdout(text: str) -> None:
        alt_state_when_summary_printed.append(out.in_alt_screen)
        normal_stdout.append(text)

    provider = ScriptedProvider([Turn(text="done!")])
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(chat_input, "stdout_write", capture_stdout)
    monkeypatch.setattr(cli_session, "provider", lambda _args: provider)
    _install_cli_timeout(monkeypatch)

    async def no_mcp(*_a: object, **_kw: object) -> tuple[list[object], list[object]]:
        return [], []

    monkeypatch.setattr(cli_session, "mcp_tools", no_mcp)

    driver_errors: list[BaseException] = []
    with create_pipe_input() as keys, create_app_session(input=keys, output=out):
        orig_cls = tui_app.FullScreenTui
        created: list[FullScreenTui] = []

        class TestFullScreenTui(orig_cls):
            def __init__(self, *args: object, **kwargs: object) -> None:
                kwargs["complete_in_thread"] = False
                super().__init__(*args, **kwargs)  # type: ignore[arg-type]
                self._driver_task: asyncio.Task[None] | None = None
                created.append(self)

            async def __aenter__(self) -> FullScreenTui:
                res = await super().__aenter__()

                async def drive() -> None:
                    try:
                        await eventually(lambda: self.mode == "prompt")
                        keys.send_text("hello\r")
                        await eventually(lambda: "done!" in self.transcript.plain_text)
                        await eventually(lambda: self.mode == "prompt")
                        keys.send_text("/quit\r")
                    except BaseException as exc:
                        driver_errors.append(exc)
                        if self.app.is_running and not self.app.is_done:
                            self.app.exit()

                self._driver_task = asyncio.create_task(drive())
                return res

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                tb: TracebackType | None,
            ) -> None:
                if self._driver_task is not None:
                    if not self._driver_task.done():
                        self._driver_task.cancel()
                    with contextlib.suppress(BaseException):
                        await self._driver_task
                    self._driver_task = None
                await super().__aexit__(exc_type, exc, tb)

        monkeypatch.setattr(tui_app, "FullScreenTui", TestFullScreenTui)
        rc = cli.main(
            [
                "chat",
                "--model",
                "test-model",
                "--base-url",
                "http://127.0.0.1:1/v1",
                "--home",
                str(tmp_path / "home"),
                "--cwd",
                str(ws),
            ]
        )

    assert not driver_errors, f"driver failed: {driver_errors!r}"
    assert rc == 0
    assert len(created) == 1
    assert out.alt_entered == 1
    assert out.alt_left == 1
    assert out.in_alt_screen is False
    # Exit summary was written AFTER leaving the alternate screen.
    assert alt_state_when_summary_printed == [False]
    summary = "".join(normal_stdout)
    assert "karox chat --resume " in summary
    assert "Session " in summary


def test_cli_inline_flag_forces_inline_mode_even_on_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import chat_input

    ws = tmp_path / "ws"
    ws.mkdir()
    captured: list[str] = []
    lines = iter(("/help", "/quit"))

    async def read(prompt: str) -> str:
        captured.append(prompt)
        return next(lines)

    def fail_fullscreen(*_a: object, **_kw: object) -> None:
        pytest.fail("FullScreenTui must not be instantiated with --inline")

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(tui_app, "FullScreenTui", fail_fullscreen)
    monkeypatch.setattr(chat_input, "terminal_io", lambda _h, **_kw: (read, read))
    monkeypatch.setattr(chat_input, "stdout_write", captured.append)
    _install_cli_timeout(monkeypatch)

    rc = cli.main(
        [
            "chat",
            "--inline",
            "--model",
            "test-model",
            "--home",
            str(tmp_path / "home"),
            "--cwd",
            str(ws),
        ]
    )
    assert rc == 0
    assert any("KaroX " in chunk for chunk in captured)


def test_cli_non_tty_falls_back_to_inline_without_fullscreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import chat_input

    ws = tmp_path / "ws"
    ws.mkdir()
    captured: list[str] = []
    lines = iter(("/quit",))

    async def read(prompt: str) -> str:
        return next(lines)

    def fail_fullscreen(*_a: object, **_kw: object) -> None:
        pytest.fail("FullScreenTui must not be instantiated when stdin/stdout are not TTYs")

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(tui_app, "FullScreenTui", fail_fullscreen)
    monkeypatch.setattr(chat_input, "terminal_io", lambda _h, **_kw: (read, read))
    monkeypatch.setattr(chat_input, "stdout_write", captured.append)
    _install_cli_timeout(monkeypatch)

    rc = cli.main(
        ["chat", "--model", "test-model", "--home", str(tmp_path / "home"), "--cwd", str(ws)]
    )
    assert rc == 0
    assert any("KaroX " in chunk for chunk in captured)
