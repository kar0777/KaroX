"""Text and pictures from and to the clipboard."""

from __future__ import annotations

import contextlib
import os
import struct
from pathlib import Path

import pytest
from tests.chat_kit import PNG, png

from karox6 import clipboard, clipboard_windows
from karox6.tools.png import encode_png


def test_windows_clipboard_bitmaps_become_png():
    header = struct.pack("<IiiHHIIiiII", 40, 2, 2, 1, 24, 0, 0, 0, 0, 0, 0)
    blue, red = bytes([255, 0, 0]), bytes([0, 0, 255])  # stored as B, G, R
    bottom_up = header + blue * 2 + b"\0\0" + red * 2 + b"\0\0"  # rows padded to 4 bytes
    out = clipboard_windows.dib_to_png(bottom_up)
    assert out == encode_png(2, 2, bytes([255, 0, 0]) * 2 + bytes([0, 0, 255]) * 2)  # red on top
    top_down = struct.pack("<IiiHHIIiiII", 40, 1, -2, 1, 32, 0, 0, 0, 0, 0, 0)
    out = clipboard_windows.dib_to_png(top_down + bytes([1, 2, 3, 255]) + bytes([4, 5, 6, 255]))
    assert out == encode_png(1, 2, bytes([3, 2, 1, 6, 5, 4]))
    eight_bit = struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 8, 0, 0, 0, 0, 0, 0) + b"\0" * 8
    with pytest.raises(clipboard.ClipboardError, match="8 bits per pixel"):
        clipboard_windows.dib_to_png(eight_bit)
    with pytest.raises(clipboard.ClipboardError, match="cut short"):
        clipboard_windows.dib_to_png(header + b"\0" * 3)


def _clipboard_tools(monkeypatch, present, outputs):
    """Stand-ins for the clipboard programs: which exist, and what each one prints."""
    calls = []
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: name if name in present else None)

    def run(command):
        calls.append(command[0])
        return outputs.get(command[0])

    monkeypatch.setattr(clipboard, "_run", run)
    return calls


def test_linux_clipboard_asks_wayland_first_then_x11(monkeypatch):
    calls = _clipboard_tools(monkeypatch, {"wl-paste", "xclip"}, {"wl-paste": PNG})
    assert clipboard._linux_png() == PNG
    assert calls == ["wl-paste"]
    # wl-paste is installed but the session is X11 (it prints nothing): xclip answers
    calls = _clipboard_tools(monkeypatch, {"wl-paste", "xclip"}, {"xclip": PNG})
    assert clipboard._linux_png() == PNG
    assert calls == ["wl-paste", "xclip"]
    # a tool is there and the clipboard holds text: no picture
    _clipboard_tools(monkeypatch, {"xclip"}, {})
    assert clipboard._linux_png() is None


def test_linux_clipboard_without_a_tool_names_what_to_install(monkeypatch):
    _clipboard_tools(monkeypatch, set(), {})
    with pytest.raises(clipboard.ClipboardError, match=r"wl-paste \(Wayland\) or xclip"):
        clipboard._linux_png()


def test_mac_clipboard_through_pngpaste_or_applescript(tmp_path, monkeypatch):
    target = tmp_path / "images" / "clipboard.png"
    calls = _clipboard_tools(monkeypatch, {"pngpaste"}, {"pngpaste": PNG})
    assert clipboard._mac_png(target) == PNG
    assert calls == ["pngpaste"]

    def osascript(command):  # the script writes the picture to the file it names
        assert command[:2] == ["osascript", "-e"]
        target.write_bytes(PNG)

    monkeypatch.setattr(clipboard, "_run", osascript)
    monkeypatch.setattr(clipboard.shutil, "which", lambda _name: None)
    assert clipboard._mac_png(target) == PNG


def test_mac_clipboard_without_a_picture_leaves_no_empty_file(tmp_path, monkeypatch):
    target = tmp_path / "images" / "clipboard.png"

    def osascript(_command):  # the script opens the file, then finds no picture to write
        target.write_bytes(b"")

    monkeypatch.setattr(clipboard, "_run", osascript)
    monkeypatch.setattr(clipboard.shutil, "which", lambda _name: None)
    assert clipboard._mac_png(target) is None
    assert not target.exists()


def test_copy_text_prefers_wl_copy_then_xclip_then_xsel(monkeypatch):
    calls = []

    def pipe(command, data):
        calls.append((command[0], data))

    monkeypatch.setattr(clipboard, "_pipe", pipe)
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: name if name != "pbcopy" else None)
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    assert clipboard.copy_text("Привет") == "wl-copy"
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: name if name in {"xsel"} else None)
    assert clipboard.copy_text("text") == "xsel"
    assert calls == [("wl-copy", "Привет".encode()), ("xsel", b"text")]


def test_copy_text_falls_back_to_osc52_and_reports_why(monkeypatch):
    sent = []
    monkeypatch.setattr(clipboard.shutil, "which", lambda _name: None)
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    assert clipboard.copy_text("over ssh", emit_osc52=sent.append) == "osc52"
    assert sent == [clipboard.osc52("over ssh")]
    with pytest.raises(clipboard.ClipboardError, match="wl-copy, xclip or xsel"):
        clipboard.copy_text("nothing works")


def test_osc52_carries_the_text_base64_for_the_terminal():
    import base64

    seq = clipboard.osc52("привет мир")
    assert seq.startswith("\x1b]52;c;")
    assert seq.endswith("\x07")
    assert base64.b64decode(seq[7:-1]) == "привет мир".encode()


def test_grab_text_reads_the_available_tool(monkeypatch):
    calls = []

    def run(command):
        calls.append(command[0])
        return b"the text"

    monkeypatch.setattr(clipboard, "_run", run)
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: name == "xclip")
    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    assert clipboard.grab_text() == "the text"
    assert calls == ["xclip"]
    # an image-only clipboard reads as no text
    monkeypatch.setattr(clipboard, "_run", lambda _c: b"")
    assert clipboard.grab_text() is None
    monkeypatch.setattr(clipboard.shutil, "which", lambda _name: None)
    with pytest.raises(clipboard.ClipboardError, match="wl-paste"):
        clipboard.grab_text()


def test_the_fake_clipboard_dir_round_trips_text_and_pictures(tmp_path, monkeypatch):
    fake = tmp_path / "clip"
    monkeypatch.setenv("KAROX_FAKE_CLIPBOARD", str(fake))
    assert clipboard.copy_text("скопировано") == "fake"
    assert (fake / "text").read_text(encoding="utf-8") == "скопировано"
    assert clipboard.grab_text() == "скопировано"
    with pytest.raises(clipboard.ClipboardError, match="no picture"):
        clipboard.grab_image(fake / "out.png")
    png(fake / "image.png", 3, 2)
    out = fake / "out.png"
    assert clipboard.grab_image(out).read_bytes() == (fake / "image.png").read_bytes()
    monkeypatch.delenv("KAROX_FAKE_CLIPBOARD")


def test_pipe_reports_a_failed_tool(monkeypatch):
    def boom(*_args, **_kwargs):
        raise OSError("gone")

    monkeypatch.setattr(clipboard.subprocess, "run", boom)
    with pytest.raises(clipboard.ClipboardError, match="wl-copy failed to start"):
        clipboard._pipe(["wl-copy"], b"x")


@pytest.mark.skipif(
    os.environ.get("KAROX_REAL_CLIPBOARD_TEST") != "1",
    reason="touches the real clipboard; KAROX_REAL_CLIPBOARD_TEST=1 runs it",
)
def test_the_real_clipboard_survives_copy_and_restore(tmp_path):
    """The user's own clipboard is saved whole (on Windows every memory format: text,
    picture, files; elsewhere the text, and a clipboard holding a picture skips the
    test, since no tool here can put it back), replaced by known texts, verified, and
    put back in a ``finally``, so a failing check in the middle cannot lose it."""
    import pickle
    import sys

    from tests.clip_tools import restore, snapshot

    sample = "karox6 clipboard test — привет"
    if sys.platform == "win32":
        api = clipboard_windows._win32()
        saved = snapshot(api)
        (tmp_path / "clipboard-backup.pickle").write_bytes(pickle.dumps(saved))  # if all else fails
        try:
            clipboard.copy_text(sample)
            assert clipboard.grab_text() == sample
            long = "строка\n" * 5000  # a big block, and a text with a NUL in it
            clipboard.copy_text(long)
            assert clipboard.grab_text() == long
            clipboard.copy_text("a\0b")
            assert clipboard.grab_text() == "ab"
        finally:
            restore(api, saved)
        assert dict(snapshot(api)) == dict(saved)
        return
    try:
        clipboard.grab_image(tmp_path / "before.png")
    except clipboard.ClipboardError:
        pass
    else:
        pytest.skip("the clipboard holds a picture this platform could not put back")
    before = None
    with contextlib.suppress(clipboard.ClipboardError):
        before = clipboard.grab_text()
    try:
        clipboard.copy_text(sample)
        assert clipboard.grab_text() == sample
    finally:
        if before is not None:
            clipboard.copy_text(before)


def test_the_applescript_names_the_file_even_with_quotes_in_its_path():
    from pathlib import PurePosixPath

    slash = chr(92)  # one backslash
    script = clipboard._mac_script(PurePosixPath(f'/Users/o"brien/a{slash}b/clipboard.png'))
    quoted = f'/Users/o{slash}"brien/a{slash}{slash}b/clipboard.png'
    assert f'POSIX file "{quoted}" with write permission' in script


def test_a_picture_never_replaces_an_earlier_one(tmp_path):
    from karox6.chat_features import store_image

    first, second = tmp_path / "a.png", tmp_path / "b.png"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    kept = [store_image(tmp_path / "s", path) for path in (first, second)]
    assert [Path(image["path"]).read_bytes() for image in kept] == [b"first", b"second"]
    assert kept[0]["media_type"] == "image/png"
