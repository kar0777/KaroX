"""How much memory a command's process tree holds, and how much the machine has left.

Used to decide whether two test runs may go side by side. Linux and Windows; elsewhere
None, and the caller then runs one at a time."""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable
from pathlib import Path

MB = 1024 * 1024
_Pair = tuple[Path, Path]


def tree_rss_mb(pid: int) -> int | None:
    """Resident memory of the command started as ``pid`` and its descendants."""
    try:
        if sys.platform.startswith("linux"):
            return _linux_session(pid)
        if sys.platform == "win32":
            return _windows_tree(pid)
    except (OSError, ValueError, AttributeError):
        return None
    return None


def available_mb() -> int | None:
    """Memory new processes can take without swapping (within the container's limit)."""
    try:
        if sys.platform.startswith("linux"):
            return _linux_available()
        if sys.platform == "win32":
            return _windows_available()
    except (OSError, ValueError, AttributeError):
        return None
    return None


def _linux_session(pid: int) -> int:
    page = int(os.sysconf("SC_PAGE_SIZE"))  # type: ignore[attr-defined,unused-ignore]
    total = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        with contextlib.suppress(OSError, ValueError, IndexError):  # it ended meanwhile
            stat = Path("/proc", entry, "stat").read_text("utf-8", "replace")
            fields = stat.rpartition(")")[2].split()
            if int(fields[3]) == pid:  # commands start in a session of their own
                total += int(fields[21]) * page
    return total // MB


def _linux_available() -> int:
    free = 0
    for line in Path("/proc/meminfo").read_text("utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            free = int(line.split()[1]) // 1024
    for limit, used in _cgroup_files():
        with contextlib.suppress(OSError, ValueError):  # "max": no limit
            left = int(limit.read_text("utf-8")) - int(used.read_text("utf-8"))
            free = min(free, max(0, left) // MB)
    return free


def _cgroup_files(top: Path = Path("/sys/fs/cgroup"), own: str | None = None) -> list[_Pair]:
    """Limit and usage files of the process's own group and those above it (v2 and v1)."""
    if own is None:
        try:
            own = Path("/proc/self/cgroup").read_text("utf-8")
        except OSError:
            own = ""
    out: list[_Pair] = []
    for line in [*own.splitlines(), "0::/", "0:memory:/"]:
        kinds, _, path = line.partition(":")[2].partition(":")
        if kinds not in ("", "memory"):
            continue
        root = top / kinds if kinds else top
        names = (
            ("memory.limit_in_bytes", "memory.usage_in_bytes")
            if kinds
            else ("memory.max", "memory.current")
        )
        group = root / path.strip("/")
        for place in (group, *group.parents):
            if not place.is_relative_to(root):
                break
            pair = (place / names[0], place / names[1])
            if pair not in out:
                out.append(pair)
    return out


def _windows_available() -> int:
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = (
            ("length", ctypes.c_ulong),
            ("load", ctypes.c_ulong),
            ("total_phys", ctypes.c_ulonglong),
            ("avail_phys", ctypes.c_ulonglong),
            ("rest", ctypes.c_ulonglong * 5),
        )

    status = Status()
    status.length = ctypes.sizeof(status)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    return int(status.avail_phys) // MB


def family(
    pid: int, children: dict[int, list[int]], look: Callable[[int], tuple[int, int] | None]
) -> int:
    """The memory of ``pid`` and its descendants; ``look`` gives when a process started and
    what it holds. Windows hands the number of an ended process out again within seconds, and
    what that one left running still names it as its parent: older than it, so not its child."""
    total, seen = 0, set[int]()
    queue = [(pid, 0)]
    while queue:
        current, parent_started = queue.pop()
        if current in seen or not current:
            continue
        seen.add(current)
        found = look(current)
        if found is None or found[0] < parent_started:
            continue
        started, held = found
        total += held
        queue += [(child, started) for child in children.get(current, [])]
    return total


def _windows_tree(pid: int) -> int:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = (
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD),
            ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD),
            ("priority", ctypes.c_long),
            ("flags", wintypes.DWORD),
            ("exe", ctypes.c_wchar * 260),
        )

    class Counters(ctypes.Structure):
        _fields_ = (
            ("size", wintypes.DWORD),
            ("faults", wintypes.DWORD),
            ("peak_working_set", ctypes.c_size_t),
            ("working_set", ctypes.c_size_t),
            ("rest", ctypes.c_size_t * 6),
        )

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(ctypes.c_ulonglong)] * 4]
    for name in ("Process32FirstW", "Process32NextW"):
        getattr(kernel32, name).argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(Counters),
        wintypes.DWORD,
    ]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (None, wintypes.HANDLE(-1).value):
        raise OSError("CreateToolhelp32Snapshot failed")
    children: dict[int, list[int]] = {}
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        more = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            children.setdefault(entry.parent, []).append(entry.pid)
            more = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)

    def look(current: int) -> tuple[int, int] | None:
        handle = kernel32.OpenProcess(0x1000, False, current)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            times = [ctypes.c_ulonglong() for _ in range(4)]
            counters = Counters()
            counters.size = ctypes.sizeof(counters)
            if not (
                kernel32.GetProcessTimes(handle, *map(ctypes.byref, times))
                and kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.size)
            ):
                return None
            return times[0].value, int(counters.working_set)
        finally:
            kernel32.CloseHandle(handle)

    return family(pid, children, look) // MB
