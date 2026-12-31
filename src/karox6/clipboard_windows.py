"""The Windows clipboard through the Win32 API."""

from __future__ import annotations

import functools
import struct
import time
import types
from typing import Any

from karox6.clipboard import ClipboardError

MAX_PIXELS = 40_000_000  # refuse absurd bitmaps before allocating for them
_OPEN_TRIES = 5  # another program may hold the clipboard for a moment
_OPEN_PAUSE = 0.02
_CF_UNICODETEXT = 13
_CF_DIB = 8
_HWND_MESSAGE = -3  # CreateWindowEx parent: a message-only window


@functools.cache
def _win32() -> Any:
    """The Win32 calls the clipboard needs, in private library objects (the shared
    ``ctypes.windll`` ones belong to everybody, so their prototypes are not ours to set)
    with every argument and result typed: a handle is 64 bits wide."""
    import ctypes
    from ctypes import wintypes

    vp, uint, dword = ctypes.c_void_p, wintypes.UINT, wintypes.DWORD
    win_dll: Any = getattr(ctypes, "WinDLL")  # noqa: B009 - Windows only
    user32 = win_dll("user32", use_last_error=True)
    kernel32 = win_dll("kernel32", use_last_error=True)

    def proto(fn: Any, restype: Any, *argtypes: Any) -> None:
        fn.restype, fn.argtypes = restype, list(argtypes)

    proto(user32.OpenClipboard, wintypes.BOOL, vp)
    proto(user32.CloseClipboard, wintypes.BOOL)
    proto(user32.EmptyClipboard, wintypes.BOOL)
    proto(user32.IsClipboardFormatAvailable, wintypes.BOOL, uint)
    proto(user32.GetClipboardData, vp, uint)
    proto(user32.SetClipboardData, vp, uint, vp)
    proto(user32.RegisterClipboardFormatW, uint, wintypes.LPCWSTR)
    proto(
        user32.CreateWindowExW,
        vp,
        dword,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        dword,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        vp,
        vp,
        vp,
        vp,
    )
    proto(user32.DestroyWindow, wintypes.BOOL, vp)
    proto(kernel32.GetConsoleWindow, vp)
    proto(kernel32.GlobalAlloc, vp, uint, ctypes.c_size_t)
    proto(kernel32.GlobalLock, vp, vp)
    proto(kernel32.GlobalUnlock, wintypes.BOOL, vp)
    proto(kernel32.GlobalFree, vp, vp)
    proto(kernel32.GlobalSize, ctypes.c_size_t, vp)
    return types.SimpleNamespace(user32=user32, kernel32=kernel32)


def _open_clipboard(user32: Any, owner: Any = None) -> None:
    for attempt in range(_OPEN_TRIES):
        if user32.OpenClipboard(owner):
            return
        if attempt + 1 < _OPEN_TRIES:
            time.sleep(_OPEN_PAUSE)
    raise ClipboardError("the clipboard is in use by another program; try again")


def _owner_window(api: Any) -> tuple[Any, bool]:
    """A window to own the clipboard while we write: a hidden message-only one (its
    predefined STATIC class needs no window procedure). Without an owner,
    ``EmptyClipboard`` leaves ``SetClipboardData`` refused. Returns (handle, ours to
    destroy); the console window stands in when no window can be made."""
    hwnd = api.user32.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, _HWND_MESSAGE, 0, 0, 0)
    if hwnd:
        return hwnd, True
    console = api.kernel32.GetConsoleWindow()
    if console:
        return console, False
    raise ClipboardError("could not create a window to own the clipboard")


def _read_global(api: Any, handle: Any) -> bytes | None:
    import ctypes

    pointer = api.kernel32.GlobalLock(handle)
    if not pointer:
        return None
    try:
        return ctypes.string_at(pointer, api.kernel32.GlobalSize(handle))
    finally:
        api.kernel32.GlobalUnlock(handle)


def _windows_text_get() -> str | None:
    api = _win32()
    _open_clipboard(api.user32)
    try:
        if not api.user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return None
        handle = api.user32.GetClipboardData(_CF_UNICODETEXT)
        data = _read_global(api, handle) if handle else None
    finally:
        api.user32.CloseClipboard()
    if data is None:
        return None
    # The block can be larger than the text: it ends at the first NUL.
    return data[: len(data) // 2 * 2].decode("utf-16-le", errors="replace").partition("\x00")[0]


def _windows_text_set(text: str) -> None:
    """CF_UNICODETEXT through the Win32 clipboard API (Cyrillic and friends survive:
    the data is UTF-16)."""
    import ctypes

    api = _win32()
    user32, kernel32 = api.user32, api.kernel32
    data = (text.replace("\x00", "") + "\x00").encode("utf-16-le")  # a NUL would end it early
    handle = kernel32.GlobalAlloc(0x0042, len(data))  # GMEM_MOVEABLE | GMEM_ZEROINIT
    if not handle:
        raise ClipboardError("could not allocate clipboard memory")
    owner, ours = None, False
    try:
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise ClipboardError("could not lock clipboard memory")
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        owner, ours = _owner_window(api)
        _open_clipboard(user32, owner)
        try:
            if not user32.EmptyClipboard():
                raise ClipboardError("could not empty the clipboard")
            if not user32.SetClipboardData(_CF_UNICODETEXT, handle):
                raise ClipboardError("SetClipboardData failed")
            handle = None  # the clipboard owns the memory now
        finally:
            user32.CloseClipboard()
    finally:
        if handle:
            kernel32.GlobalFree(handle)
        if ours:
            user32.DestroyWindow(owner)


def dib_to_png(dib: bytes) -> bytes:
    """A Windows device-independent bitmap (CF_DIB: header + pixels, 24 or 32 bits per
    pixel, uncompressed) as PNG bytes."""
    from karox6.tools.png import bgra_to_rgb, encode_png

    if len(dib) < 40:
        raise ClipboardError("the clipboard bitmap is damaged")
    size, width, height, _planes, bits, compression = struct.unpack_from("<IiiHHI", dib, 0)
    top_down = height < 0
    height = abs(height)
    if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
        raise ClipboardError("the clipboard bitmap has an unusable size")
    if bits not in (24, 32) or compression not in (0, 3):
        raise ClipboardError(f"clipboard bitmaps with {bits} bits per pixel are not supported")
    offset = size + (12 if compression == 3 and size == 40 else 0)  # BI_BITFIELDS masks
    stride = (width * bits // 8 + 3) & ~3
    if len(dib) < offset + stride * height:
        raise ClipboardError("the clipboard bitmap is cut short")
    rows = []
    for y in range(height):
        source = y if top_down else height - 1 - y
        row = dib[offset + source * stride : offset + source * stride + width * bits // 8]
        if bits == 32:
            rows.append(bgra_to_rgb(row))
        else:
            rgb = bytearray(row)
            rgb[0::3], rgb[2::3] = row[2::3], row[0::3]
            rows.append(bytes(rgb))
    return encode_png(width, height, b"".join(rows))


def _windows_png() -> bytes | None:
    api = _win32()
    user32 = api.user32
    png_format = user32.RegisterClipboardFormatW("PNG")
    _open_clipboard(user32)
    try:
        for fmt in (png_format, _CF_DIB):
            if not fmt or not user32.IsClipboardFormatAvailable(fmt):
                continue
            handle = user32.GetClipboardData(fmt)
            data = _read_global(api, handle) if handle else None
            if data:
                break
        else:
            return None
    finally:
        user32.CloseClipboard()
    return data if fmt == png_format else dib_to_png(data)
