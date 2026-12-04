"""Test watch: which test a silent pytest run is in.

A test run piped to ``tail`` shows nothing until it ends; when one test hangs (a network test
without network) the model waits out its whole wait limit, 400-600 s in the bench, without
knowing the run is stuck. With the watch on, KaroX loads a tiny pytest plugin into its pytest
commands (``PYTEST_PLUGINS``, its directory appended to ``PYTHONPATH``) that appends one line
per test start and finish to a file in the session directory. A silent run's status then names
how many tests finished, which failed, and which test it is in and for how long; a wait on a
background job comes back early, once per test, when a single test has run for HANG_S.

Only where loading the plugin cannot break the run: never when the command sets PYTHONPATH or
PYTEST_PLUGINS itself, runs python in isolated mode, or hands the run to another environment
(tox, nox, docker, ssh, sudo). If the plugin still fails to load, KaroX says the error is its
own and turns the watch off for the session."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

MODULE = "karox_pytest_watch"  # + a per-session suffix: no clash with a user's module
HANG_S = 90.0
POLL_S = 5.0  # how often a wait looks at the watch file
PYTEST = re.compile(r"\b(py\.test|pytest)\b")
UNSAFE = re.compile(
    r"PYTHONPATH|PYTEST_PLUGINS|python[\w.]*\s+-[A-Za-z]*[IE]\b|\benv\s+-i\b"
    r"|\b(?:tox|nox|docker|podman|ssh|sudo)\b"
)
LOAD_ERROR = re.compile(rf"Error importing plugin \"?{MODULE}|No module named '?{MODULE}")
# Only the first pytest process writes: a pytest a test starts (subprocess) and xdist workers
# inherit the environment but stay silent (xdist's controller sees its workers' tests).
PLUGIN = '''"""Loaded into pytest by KaroX: test starts/finishes, failure causes and the
totals to $KAROX_PYTEST_WATCH. Every hook swallows its own errors: it must never change a run."""
import json
import os
import time

_PATH = None
if os.environ.get("KAROX_PYTEST_WATCH") and not os.environ.get("KAROX_PYTEST_WATCH_OWNER"):
    _PATH = os.environ["KAROX_PYTEST_WATCH"]
    os.environ["KAROX_PYTEST_WATCH_OWNER"] = str(os.getpid())
_COUNTS = {}
_DEPTH = [0]  # a pytest.main() a test calls runs a nested session: it stays silent
_OUTER = [None]
_PATHS = {}  # running test -> its file (a node id can be relative to another directory)
_CAUSES = [0]
_MAX_CAUSES = 200
_DETAIL_BYTES = [0]
_SHOW_CAPTURE = [True]  # --show-capture=no: captured output stays out of the file too
_MAX_DETAIL_BYTES = 2000000
_ITEM_CHARS = 8000


def _detail(nodeid, when, report):
    """The whole failure (traceback, captured output) to the details file: the model reads it
    instead of running the tests again to see what a filtered output hid."""
    if not _PATH or _DEPTH[0] > 1 or _DETAIL_BYTES[0] > _MAX_DETAIL_BYTES:
        return
    try:
        if _DETAIL_BYTES[0] + _ITEM_CHARS * 3 > _MAX_DETAIL_BYTES:
            _DETAIL_BYTES[0] = _MAX_DETAIL_BYTES + 1
            with open(_PATH + ".details", "a", encoding="utf-8") as fh:
                fh.write("[KaroX: the size limit is reached; later failures are not here]")
            return
        text = getattr(report, "longreprtext", "") or str(report.longrepr)
        if len(text) > _ITEM_CHARS:
            text = text[: _ITEM_CHARS // 4] + "\\n[...]\\n" + text[-_ITEM_CHARS * 3 // 4 :]
        parts = ["===== %s [%s]" % (nodeid, when), text]
        shown = _SHOW_CAPTURE[0]
        for title, content in getattr(report, "sections", []) or []:
            if shown and content and content.strip():
                parts += ["----- %s -----" % title, content[-_ITEM_CHARS // 2 :]]
        block = "\\n".join(parts) + "\\n\\n"
        _DETAIL_BYTES[0] += len(block)
        with open(_PATH + ".details", "a", encoding="utf-8") as fh:
            fh.write(block)
    except Exception:
        pass


def _write(kind, payload):
    if _PATH and _DEPTH[0] <= 1:
        try:
            with open(_PATH, "a", encoding="utf-8") as fh:
                fh.write("%s %.1f %s\\n" % (kind, time.time(), payload))
        except Exception:
            pass


def _short(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _where(longrepr):
    try:
        locs = [e.reprfileloc for e in longrepr.reprtraceback.reprentries
                if getattr(e, "reprfileloc", None) is not None]
        own = [l for l in locs if "site-packages" not in str(l.path).replace("\\\\", "/")]
        loc = (own or locs)[-1]
        return "%s:%s" % (loc.path, loc.lineno)
    except Exception:
        try:
            return "%s:%s" % (longrepr.reprcrash.path, longrepr.reprcrash.lineno)
        except Exception:
            return ""


def _message(longrepr):
    try:
        text = longrepr.reprcrash.message
    except Exception:
        lines = [l for l in str(longrepr).splitlines() if l.strip()]
        marked = [l[1:] for l in lines if l.startswith("E ")]
        text = marked[-1] if marked else (lines[-1] if lines else "")
    parts = [l.strip() for l in str(text).splitlines() if l.strip()]
    return _short(" | ".join(parts[:3]), 240)


def _cause(nodeid, when, longrepr):
    _CAUSES[0] += 1
    if _CAUSES[0] > _MAX_CAUSES:
        return
    _write("C", json.dumps({"id": nodeid, "when": when, "where": _where(longrepr),
                            "msg": _message(longrepr), "path": _PATHS.get(nodeid, "")}))


def pytest_sessionstart(session):
    if _OUTER[0] is None:
        _OUTER[0] = session
        _DEPTH[0] = 1
        _COUNTS.clear()
        _COUNTS.update(passed=0, failed=0, errors=0, skipped=0)
        _CAUSES[0] = 0
        _DETAIL_BYTES[0] = 0
        try:
            _SHOW_CAPTURE[0] = session.config.getoption("showcapture", "all") != "no"
        except Exception:
            _SHOW_CAPTURE[0] = True
        try:
            _write("R", str(session.config.rootpath))
            _write("P", str(os.getpid()))
        except Exception:
            pass
    else:
        _DEPTH[0] += 1


def pytest_runtest_protocol(item, nextitem):
    try:
        if _DEPTH[0] == 1:
            _PATHS[item.nodeid] = str(item.path)
    except Exception:
        pass


def pytest_runtest_logstart(nodeid, location):
    _write("S", nodeid)


def pytest_runtest_logreport(report):
    try:
        if _DEPTH[0] != 1:
            return
        if report.failed:
            kind = "errors" if report.when in ("setup", "teardown") else "failed"
            _COUNTS[kind] = _COUNTS.get(kind, 0) + 1
            _write("X", report.nodeid)
            _cause(report.nodeid, report.when, report.longrepr)
            _detail(report.nodeid, report.when, report)
        elif hasattr(report, "wasxfail"):  # xfailed / xpassed: pytest counts them apart
            pass
        elif report.when == "call" and report.passed:
            _COUNTS["passed"] = _COUNTS.get("passed", 0) + 1
        elif report.skipped:
            _COUNTS["skipped"] = _COUNTS.get("skipped", 0) + 1
    except Exception:
        pass


def pytest_collectreport(report):
    try:
        if report.failed and _DEPTH[0] == 1:
            _COUNTS["errors"] = _COUNTS.get("errors", 0) + 1
            _write("X", report.nodeid or "(collection)")
            _cause(report.nodeid or "(collection)", "collect", report.longrepr)
            _detail(report.nodeid or "(collection)", "collect", report)
    except Exception:
        pass


def pytest_runtest_logfinish(nodeid, location):
    _write("F", nodeid)
    _PATHS.pop(nodeid, None)


def pytest_sessionfinish(session, exitstatus):
    if session is not _OUTER[0]:
        _DEPTH[0] = max(_DEPTH[0] - 1, 1)
        return
    try:
        _DEPTH[0] = 1
        _write("T", json.dumps(dict(_COUNTS, exit=int(exitstatus))))
    except Exception:
        pass
    _OUTER[0] = None
    _DEPTH[0] = 0
'''
STATUS = {
    "fail": "failed before this session's changes too",
    "pass": "passed before this session's changes",
    "absent": "not in the code before this session's changes",
    "unknown": "not checked against the code before this session's changes",
    "skip": "skipped before this session's changes",
    "alone": "passes when run alone, before and after this session's changes: it fails only in "
    "this bigger run (test order or shared state)",
}
BLOCK_CAP = 1200


@dataclass(slots=True)
class Progress:
    finished: int
    failed: list[str]
    running: str | None  # the test that has run longest, if any
    running_s: float
    open: dict[str, float] = field(default_factory=dict)  # running test -> start time


def read_progress(
    path: Path, now: float | None = None, *, last_session: bool = False
) -> Progress | None:
    """What the watch file says so far, or None when it has no line; ``last_session``: only
    what the last pytest session in it wrote."""
    try:
        text = path.read_text("utf-8", "replace")
    except OSError:
        return None
    open_: dict[str, float] = {}
    finished = 0
    failed: dict[str, None] = {}
    for line in text.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3:
            continue
        kind, at, node = parts
        try:
            stamp = float(at)
        except ValueError:
            continue
        if kind == "R" and last_session:
            open_, finished, failed = {}, 0, {}
        elif kind == "S":
            open_[node] = stamp
        elif kind == "F":
            if open_.pop(node, None) is not None:
                finished += 1
        elif kind == "X":
            failed[node] = None
    if not open_ and not finished:
        return None
    now = time.time() if now is None else now
    running = min(open_, key=lambda n: open_[n]) if open_ else None
    running_s = now - open_[running] if running else 0.0
    return Progress(finished, list(failed), running, running_s, open_)


@dataclass(slots=True)
class Cause:
    id: str
    when: str
    where: str
    msg: str
    path: str = ""  # the test's file, when the plugin saw the item run


@dataclass(slots=True)
class RunReport:
    rootdir: str | None
    causes: list[Cause]
    totals: dict[str, int] | None  # None: the session did not finish (killed, crashed)
    sessions: int = 1  # pytest sessions in the file; the report is the last one's
    pid: int | None = None  # the session's pytest process
    failed_ids: list[str] = field(default_factory=list)  # every failing test (no cap)


def read_reports(path: Path) -> list[RunReport]:
    """Each pytest session's failure causes and totals, in order (``pytest a && pytest b``
    writes two); ``sessions`` of each is their count."""
    try:
        text = path.read_text("utf-8", "replace")
    except OSError:
        return []
    reports: list[RunReport] = []
    current: RunReport | None = None
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        payload = rest.partition(" ")[2]
        try:
            if kind == "R":
                current = RunReport(payload, [], None)
                reports.append(current)
                continue
            if current is None:
                current = RunReport(None, [], None)
                reports.append(current)
            if kind == "P":
                current.pid = int(payload)
            elif kind == "X":
                current.failed_ids.append(payload)
            elif kind == "C":
                data = json.loads(payload)
                if isinstance(data, dict):
                    fields = [str(data.get(k) or "") for k in ("id", "when", "where", "msg")]
                    if fields[0] and fields[1]:
                        nid, when, where, msg = fields
                        path_ = str(data.get("path") or "")
                        current.causes.append(Cause(nid, when, where, msg, path_))
            elif kind == "T":
                data = json.loads(payload)
                if isinstance(data, dict) and "exit" in data:
                    current.totals = {str(k): int(v) for k, v in data.items()}
        except (ValueError, TypeError, AttributeError, OverflowError):
            continue
    reports = [r for r in reports if r.rootdir or r.causes or r.totals is not None]
    for r in reports:
        r.sessions = len(reports)
    return reports


def read_report(path: Path) -> RunReport | None:
    """The last pytest session's report, or None without any line."""
    reports = read_reports(path)
    return reports[-1] if reports else None


def _alive(pid: int) -> bool | None:
    """Whether process ``pid`` runs; None when that cannot be told."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return False if ctypes.get_last_error() == 87 else None  # type: ignore[attr-defined,unused-ignore]  # 87: no such pid
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return None
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError, ValueError):
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return None
    return True


def _visible(msg: str, output: str) -> bool:
    """Whether the output the model sees already carries every line of this error."""
    parts = [p.strip().removesuffix("...").strip() for p in msg.split(" | ")]
    if sum(len(p) for p in parts) < 8:  # too short to tell one error from another
        return False
    seen = " ".join(output.split())
    return all(p in seen for p in parts if p)


SUMMARY = re.compile(
    r"\b\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b[^\n]*"
    r" in \d+(?:\.\d+)?s|no tests ran in"
)


def _head(report: RunReport, index: int | None) -> str:
    t = report.totals or {}
    label = f"pytest run {index} of {report.sessions}" if index else "pytest"
    head = f"[KaroX {label}: exit {t.get('exit', '?')}; {t.get('passed', 0)} passed"
    head += f", {t.get('failed', 0)} failed"
    if t.get("errors"):
        head += f", {t['errors']} errors"
    if t.get("skipped"):
        head += f", {t['skipped']} skipped"
    return head


def report_block(
    report: RunReport,
    output: str,
    statuses: dict[str, str],
    *,
    index: int | None = None,
    cap: int = BLOCK_CAP,
) -> str:
    """One compact block after a finished pytest run with failures: totals, then each
    distinct cause once (the error and where it was raised, unless the output already shows
    it) with the tests that share it and, with the baseline check, how they did before this
    session's changes. ``statuses`` maps cause ids to pass | fail | absent | skip."""
    t = report.totals
    if t is None:
        return ""
    head = _head(report, index)
    if not report.causes:  # a run without failures: its totals only when a filter hid them
        hidden = not SUMMARY.search(output) or report.sessions > 1
        return f"\n{head}]" if hidden else ""
    groups: dict[tuple[str, str], list[Cause]] = {}
    for cause in report.causes:
        groups.setdefault((cause.when, cause.msg), []).append(cause)
    lines = [head + "]"]
    shown = 0
    for (when, msg), members in groups.items():
        first = members[0]
        label = first.id + (f" (+{len(members) - 1} more, same error)" if len(members) > 1 else "")
        if when not in ("call", "collect"):
            label += f" [in {when}]"
        if statuses:
            kinds = [statuses.get(m.id) or "unknown" for m in members]
            kinds = [k if k in STATUS else "unknown" for k in kinds]
            if len(set(kinds)) == 1 and len(members) == 1:
                label += f" | {STATUS[kinds[0]]}"
            elif len(set(kinds)) == 1:
                label += f" | all {STATUS[kinds[0]]}"
            else:
                label += " | " + ", ".join(
                    f"{kinds.count(k)} {STATUS[k]}" for k in dict.fromkeys(kinds)
                )
        if not _visible(msg, output):
            detail = f"  {first.where}: {msg}".rstrip(": ")
        elif first.where:
            detail = f"  (error shown above; raised at {first.where})"
        else:
            detail = "  (error shown above)"
        block = "\n".join([*lines, label, detail])
        if len(block) > cap - 40:  # room for the "more" line
            break
        lines += [label, detail]
        shown += 1
    if shown < len(groups):
        lines.append(f"(+{len(groups) - shown} more distinct errors)")
    return "\n" + "\n".join(lines)


def repo_id(report: RunReport, cause: Cause, root: Path) -> str | None:
    """The cause's node id from the repository top level: its file as the plugin saw it run,
    else (xdist workers run it elsewhere) the id's file under pytest's rootdir."""
    file, sep, rest = cause.id.partition("::")
    if cause.path:
        target = Path(cause.path)
    elif report.rootdir is not None:
        target = Path(report.rootdir) / file
    else:
        return None
    try:
        rel = target.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return None
    return rel.as_posix() + sep + rest


def unfinished_block(path: Path, report: RunReport | None) -> str:
    """A pytest session that started but never wrote its totals: the run was killed (a
    `timeout`, a crash) before pytest could say so; a pipe to `tail` hides even that."""
    if report is None or report.totals is not None or report.rootdir is None:
        return ""
    if report.pid is None or _alive(report.pid) is not False:
        return ""  # `pytest > log &`: the shell is done, pytest may still run
    head = "[KaroX: pytest did not finish (killed or crashed before its summary)"
    progress = read_progress(path, last_session=True)
    if progress is None:
        return f"\n{head}; no test finished.]"
    text = f"{head}; {progress.finished} tests finished"
    if progress.failed:
        shown = ", ".join(progress.failed[:3])
        more = f" (+{len(progress.failed) - 3} more)" if len(progress.failed) > 3 else ""
        text += f", {len(progress.failed)} failed ({shown}{more})"
    if progress.running:
        text += f"; it was in {progress.running}"
    return f"\n{text}.]"


def describe(progress: Progress) -> str:
    """One sentence for the model."""
    text = f" pytest so far: {progress.finished} tests finished"
    if progress.failed:
        shown = ", ".join(progress.failed[:3])
        more = f" (+{len(progress.failed) - 3} more)" if len(progress.failed) > 3 else ""
        text += f", {len(progress.failed)} failed ({shown}{more})"
    if progress.running:
        text += f"; now in {progress.running} for {int(progress.running_s)} s"
    return text + "."


def hang_note(progress: Progress) -> str:
    """Why KaroX stopped waiting: the test that has not finished and the run so far."""
    return (
        f"\n[KaroX stopped waiting: {progress.running} has run for "
        f"{int(progress.running_s)} s without finishing.{describe(progress)} The command "
        "keeps running in the background.]"
    )


async def watch_wait(
    wait: Callable[[float], Awaitable[bool]],
    path: Path | None,
    reported: dict[tuple[str, float], float],
    limit_s: float,
    poll_s: float,
) -> tuple[bool, Progress | None]:
    """``wait(limit_s)`` in slices, stopping early when a test of the run has hung:
    (finished, the hang's progress or None)."""
    if path is None:
        return await wait(limit_s), None
    end = time.monotonic() + limit_s
    while (left := end - time.monotonic()) > 0:
        if await wait(min(left, poll_s)):
            return True, None
        if (progress := PytestWatch.stuck(path, reported)) is not None:
            return False, progress
    return False, None


@dataclass(slots=True)
class PytestWatch:
    directory: Path  # holds the plugin module
    module: str
    off: bool = False

    @classmethod
    def create(cls, session_dir: Path) -> PytestWatch | None:
        directory = session_dir / "testwatch"
        module = f"{MODULE}_{os.getpid()}_{time.monotonic_ns() % 10**9}"
        if os.pathsep in str(directory):  # a list separator in the path would split it
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{module}.py").write_text(PLUGIN, encoding="utf-8")
        except OSError:
            return None
        return cls(directory, module)

    def env(self, command: str, env: dict[str, str]) -> tuple[dict[str, str], Path] | None:
        """Environment that loads the plugin into this command's pytest, and the file it
        writes; None where that could change or break the run."""
        if self.off or not PYTEST.search(command) or UNSAFE.search(command):
            return None
        merged = {**os.environ, **env}
        if merged.get("PYTEST_PLUGINS"):
            return None
        path = self.directory / f"watch-{time.monotonic_ns()}.log"
        old = merged.get("PYTHONPATH", "")
        pythonpath = os.pathsep.join([p for p in (old, str(self.directory)) if p])
        return {
            "PYTEST_PLUGINS": self.module,
            "PYTHONPATH": pythonpath,
            "KAROX_PYTEST_WATCH": str(path),
        }, path

    def load_failed(self, output: str) -> str:
        """A note when the plugin could not load (the watch is then off for the session)."""
        if self.off or not LOAD_ERROR.search(output):
            return ""
        self.off = True
        return (
            f"[KaroX: the error about {MODULE} above is KaroX's own: it could not load its "
            "pytest watcher in this environment. The watcher is now off; rerun the command.]"
        )

    @staticmethod
    def stuck(path: Path, reported: dict[tuple[str, float], float]) -> Progress | None:
        """The run's progress when a test has run for HANG_S, and again each time it has run
        twice as long as when a wait last came back for it (90, 180, 360 s): a model that
        waits again on a reported hang does not wait out its whole limit blind. ``running``
        is then that test; ``reported`` maps (test, start) to its time at the last return."""
        progress = read_progress(path, last_session=True)  # a killed run's tests stay open
        if progress is None:
            return None
        now = time.time()
        hung = [
            (start, node)
            for node, start in progress.open.items()
            if now - start >= max(HANG_S, 2 * reported.get((node, start), 0.0))
        ]
        if not hung:
            return None
        start, node = min(hung)
        reported[(node, start)] = now - start
        progress.running, progress.running_s = node, now - start
        return progress

    def cleanup(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
