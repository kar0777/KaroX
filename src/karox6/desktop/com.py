"""Just enough COM over ctypes to call UI Automation: no comtypes, no pywin32.

A ``Com`` wraps an interface pointer and calls its methods by vtable index; every method
returns an HRESULT, which ctypes turns into OSError on failure.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes as w
from functools import cache
from typing import Any

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("COM is Windows-only")

ole32 = ctypes.WinDLL("ole32")
oleaut32 = ctypes.WinDLL("oleaut32")
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, w.DWORD]
ole32.CoInitializeEx.restype = ctypes.HRESULT
ole32.CoCreateInstance.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    w.DWORD,
    ctypes.c_void_p,
    ctypes.c_void_p,
]
ole32.CoCreateInstance.restype = ctypes.HRESULT
oleaut32.SysAllocStringLen.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
oleaut32.SysAllocStringLen.restype = ctypes.c_void_p
oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
oleaut32.SysStringLen.argtypes = [ctypes.c_void_p]
oleaut32.SysStringLen.restype = ctypes.c_uint
oleaut32.VariantClear.argtypes = [ctypes.c_void_p]
oleaut32.VariantClear.restype = ctypes.HRESULT
oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(w.LONG)]
oleaut32.SafeArrayGetLBound.restype = ctypes.HRESULT
oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(w.LONG)]
oleaut32.SafeArrayGetUBound.restype = ctypes.HRESULT
oleaut32.SafeArrayAccessData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
oleaut32.SafeArrayAccessData.restype = ctypes.HRESULT
oleaut32.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
oleaut32.SafeArrayUnaccessData.restype = ctypes.HRESULT

COINIT_MULTITHREADED = 0
CLSCTX_INPROC_SERVER = 1
RPC_E_CHANGED_MODE = -2147417850
VT_I4, VT_R8, VT_BSTR, VT_BOOL, VT_ARRAY = 3, 5, 8, 11, 0x2000


class GUID(ctypes.Structure):
    _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, text: str) -> GUID:
        hexes = text.strip("{}").replace("-", "")
        raw = bytes.fromhex(hexes)
        guid = cls(int(hexes[:8], 16), int(hexes[8:12], 16), int(hexes[12:16], 16))
        guid.d[:] = list(raw[8:])
        return guid


class VARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("r1", ctypes.c_ushort),
        ("r2", ctypes.c_ushort),
        ("r3", ctypes.c_ushort),
        ("value", ctypes.c_longlong),
        ("extra", ctypes.c_void_p),
    ]


class RECT(ctypes.Structure):
    _fields_ = [("left", w.LONG), ("top", w.LONG), ("right", w.LONG), ("bottom", w.LONG)]


@cache
def _prototype(argtypes: tuple[Any, ...]) -> Any:
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)


class Com:
    """An owned interface pointer. ``release`` it exactly once."""

    __slots__ = ("ptr",)

    def __init__(self, ptr: int) -> None:
        self.ptr = ptr

    def call(self, index: int, *args: Any, types: tuple[Any, ...] = ()) -> None:
        if not self.ptr:  # released: calling through it would crash the process
            raise OSError("the COM object was released")
        table = ctypes.cast(
            ctypes.c_void_p(self.ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        )
        method = _prototype(types or (ctypes.c_void_p,) * len(args))(table[0][index])
        method(self.ptr, *args)

    def get(self, index: int, *args: Any, types: tuple[Any, ...] = ()) -> Com | None:
        """A method whose last parameter receives an interface pointer."""
        out = ctypes.c_void_p()
        types = types or (ctypes.c_void_p,) * len(args)
        self.call(index, *args, ctypes.byref(out), types=(*types, ctypes.c_void_p))
        return Com(out.value) if out.value else None

    def query(self, iid: GUID) -> Com | None:
        try:
            return self.get(0, ctypes.byref(iid))
        except OSError:
            return None

    def release(self) -> None:
        if self.ptr:
            table = ctypes.cast(
                ctypes.c_void_p(self.ptr), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
            )
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[0][2])(self.ptr)
            self.ptr = 0


def initialize() -> None:
    """COM for this thread, in the multithreaded apartment UI Automation clients want."""
    try:
        ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    except OSError as exc:
        if exc.winerror != RPC_E_CHANGED_MODE:  # already initialized another way: fine
            raise


def create(clsid: str, iid: str) -> Com:
    out = ctypes.c_void_p()
    ole32.CoCreateInstance(
        ctypes.byref(GUID.parse(clsid)),
        None,
        CLSCTX_INPROC_SERVER,
        ctypes.byref(GUID.parse(iid)),
        ctypes.byref(out),
    )
    if not out.value:
        raise OSError(f"CoCreateInstance({clsid}) returned nothing")
    return Com(out.value)


def bstr(text: str) -> int:
    """A real BSTR (length-prefixed), for methods that marshal it to another process."""
    return int(oleaut32.SysAllocStringLen(text, len(text)) or 0)


def free_bstr(value: int) -> None:
    """Free a string made by ``bstr``."""
    oleaut32.SysFreeString(value)


def take_bstr(ptr: int | None) -> str:
    if not ptr:
        return ""
    try:
        return ctypes.wstring_at(ptr, oleaut32.SysStringLen(ptr))
    finally:
        oleaut32.SysFreeString(ptr)


def take_variant(variant: VARIANT) -> Any:
    """The value as Python (str, int, float, bool, tuple of ints), None for anything else;
    the variant is cleared."""
    try:
        vt = variant.vt
        if vt == VT_BSTR:
            ptr = variant.value
            return ctypes.wstring_at(ptr, oleaut32.SysStringLen(ptr)) if ptr else ""
        if vt == VT_I4:
            return ctypes.c_int32(variant.value & 0xFFFFFFFF).value
        if vt == VT_BOOL:
            return bool(variant.value & 0xFFFF)
        if vt == VT_R8:
            return ctypes.c_double.from_buffer_copy(ctypes.c_longlong(variant.value)).value
        if vt == VT_ARRAY | VT_I4:
            return _int_array(variant.value)
        return None
    finally:
        oleaut32.VariantClear(ctypes.byref(variant))


def _int_array(array: int) -> tuple[int, ...]:
    if not array:
        return ()
    low, high = w.LONG(), w.LONG()
    oleaut32.SafeArrayGetLBound(array, 1, ctypes.byref(low))
    oleaut32.SafeArrayGetUBound(array, 1, ctypes.byref(high))
    count = high.value - low.value + 1
    if count <= 0:
        return ()
    data = ctypes.c_void_p()
    oleaut32.SafeArrayAccessData(array, ctypes.byref(data))
    try:
        return tuple((ctypes.c_int32 * count).from_address(data.value or 0))
    finally:
        oleaut32.SafeArrayUnaccessData(array)
