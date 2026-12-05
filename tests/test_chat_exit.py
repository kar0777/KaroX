import io
import threading

from karox6 import chat_exit


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_exit_resets_mouse_modes_and_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_exit, "_state", {})
    registered = []
    monkeypatch.setattr(chat_exit.atexit, "register", registered.append)
    monkeypatch.setattr(chat_exit.threading, "excepthook", threading.excepthook)
    out = Tty()
    path = chat_exit.install(tmp_path, out)
    assert path == tmp_path / "logs" / "chat-exit.log"
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        chat_exit.note_error(exc)
    registered[0]()  # the atexit hook
    assert out.getvalue() == chat_exit.RESET_TERMINAL
    text = path.read_text(encoding="utf-8")
    assert " start pid=" in text
    assert "RuntimeError: boom" in text
    assert " exit pid=" in text


def test_no_reset_written_to_a_pipe(tmp_path, monkeypatch):
    monkeypatch.setattr(chat_exit, "_state", {})
    registered = []
    monkeypatch.setattr(chat_exit.atexit, "register", registered.append)
    monkeypatch.setattr(chat_exit.threading, "excepthook", threading.excepthook)
    out = io.StringIO()
    chat_exit.install(tmp_path, out)
    registered[0]()
    assert out.getvalue() == ""
