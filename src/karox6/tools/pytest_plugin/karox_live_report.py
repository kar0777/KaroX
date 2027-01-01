"""pytest plugin of final_check, loaded into the project's own pytest by ``-p``.

It writes each result to a file as it comes, so a run that has to be killed (Windows has no
Ctrl+C for a hidden process) still tells what passed and which test was running. It runs in
the project's Python, which may be older than KaroX's: standard library only, nothing modern."""

import json
import os
from typing import Any

import pytest

_path = os.environ.pop("KAROX_LIVE_REPORT", "")  # popped: not for pytest runs inside the tests
_out: Any = open(_path, "a", encoding="ascii", buffering=1) if _path else None  # noqa: SIM115

# The tests to run before the others: [file or directory, the rest of the id].
_first = json.loads(os.environ.pop("KAROX_RUN_FIRST", "[]"))


def _write(*row: Any) -> None:
    if _out is not None and not _out.closed:
        _out.write(json.dumps(row) + "\n")


def pytest_unconfigure() -> None:
    if _out is not None:
        _out.close()


def pytest_collectreport(report: Any) -> None:
    if report.failed:
        _write("bad", report.nodeid)


@pytest.hookimpl(trylast=True)  # type: ignore[untyped-decorator,unused-ignore]
def pytest_collection_modifyitems(items: Any) -> None:
    def later(item: Any) -> bool:
        path = os.path.realpath(str(getattr(item, "path", None) or item.fspath))
        name = item.nodeid.partition("::")[2]
        for place, rest in _first:
            here = path == place or path.startswith(place + os.sep)
            if here and (not rest or name == rest or name.startswith((rest + "::", rest + "["))):
                return False
        return True

    if _first:
        items.sort(key=later)


def pytest_runtest_logstart(nodeid: str) -> None:
    _write("start", nodeid)


def pytest_runtest_logreport(report: Any) -> None:
    if report.failed:
        _write("bad", report.nodeid)
    elif report.skipped:
        _write("skip", report.nodeid)
    elif report.when == "call":
        _write("ok", report.nodeid)


def pytest_runtest_logfinish(nodeid: str) -> None:
    _write("end", nodeid)
