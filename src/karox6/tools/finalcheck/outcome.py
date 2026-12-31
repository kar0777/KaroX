"""One pytest run's results, from its JUnit report or what the live plugin wrote."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.finalcheck.targets import NOT_FOUND

_SUMMARY = re.compile(r"^=* ?((?:\d+ [a-z]+(?:, )?)+ in [\d.]+s.*?|no tests ran.*?) ?=*$", re.M)
Case = tuple[str, str]


@dataclass(slots=True)
class Outcome:
    """One pytest run: ``cases`` maps test ids to ok | bad | skip. An id is the path from
    the repository top level and the test name; of a file that does not load, its path."""

    seconds: float = 0.0
    code: int | None = None  # None: stopped at the time limit
    text: str = ""
    cases: dict[str, str] = field(default_factory=dict)
    peak_mb: int | None = None
    stopped: bool = False  # by KaroX, to free memory: runs again later
    running: list[str] = field(default_factory=list)  # tests without an end at the time limit

    @property
    def bad(self) -> list[str]:
        return [k for k, v in self.cases.items() if v == "bad"]

    @property
    def not_loaded(self) -> set[str]:
        """Files that do not load, a conftest.py among them."""
        named = {i.partition("::")[0] for i in self.bad if "::" not in i}
        return named | {
            target.strip().partition("::")[0]
            for kind, target in NOT_FOUND.findall(self.text)
            if kind != "not found:"
        }

    def state(self, i: str) -> str:
        """The test's result, "unknown" without one. A file that did not load was reported
        under its path: it is well when the run got results from it."""
        if i not in self.cases and "::" not in i:
            kinds = {v for c, v in self.cases.items() if c.startswith(f"{i}::")}
            return "unknown" if not kinds else "skip" if kinds == {"skip"} else "ok"
        return self.cases.get(i, "unknown")

    def of(self, cases: Sequence[str]) -> str:
        kinds = [self.cases[c] for c in cases]
        names = (("ok", "passed"), ("bad", "failed"), ("skip", "skipped"))
        return ", ".join(f"{kinds.count(k)} {name}" for k, name in names if k in kinds)

    def count(self) -> str:
        found = _SUMMARY.findall(self.text)
        if found:
            return re.sub(r" in [\d.]+s.*", "", found[-1])
        kinds = list(self.cases.values())
        return f"{kinds.count('ok')} passed, {kinds.count('bad')} failed"


def read_cases(path: Path) -> dict[tuple[str, str], str]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}
    out: dict[tuple[str, str], str] = {}
    for case in root.iter("testcase"):
        if not case.get("name"):
            continue  # it was running when pytest was interrupted: no result
        kinds = {child.tag for child in case}
        key = (case.get("classname") or "", case.get("name") or "")
        state = "bad" if kinds & {"failure", "error"} else "skip" if "skipped" in kinds else "ok"
        # a test that passes and then errors in teardown is listed twice
        out[key] = "bad" if "bad" in (state, out.get(key)) else state
    return out


def read_live(path: Path) -> tuple[dict[Case, str], list[Case]]:
    """What the plugin wrote: cases named as in the JUnit report, the tests without an end."""
    cases: dict[Case, str] = {}
    running: dict[Case, None] = {}  # several under pytest-xdist
    try:
        rows = path.read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return cases, []
    for row in rows:
        try:
            kind, node = json.loads(row)
        except ValueError:
            continue  # killed while writing it
        address, bracket, params = node.partition("[")
        file, *inner = address.split("::")
        names = [file.replace("/", ".").removesuffix(".py"), *inner]
        key = (".".join(names[:-1]), names[-1] + bracket + params)
        if kind == "start":
            running[key] = None
        elif kind == "end":
            running.pop(key, None)
        else:
            cases[key] = "bad" if cases.get(key) == "bad" else kind
    return cases, list(running)
