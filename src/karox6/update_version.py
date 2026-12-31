"""Which KaroX is installed, and which of two versions is newer."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from karox6.update_process import _run, _same_python

_VERSION_LINE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.MULTILINE)
_PEP440 = re.compile(
    r"^v?(\d+(?:\.\d+)*)(?:[-_.]?(a|b|rc|alpha|beta|c)[-_.]?(\d*))?"
    r"(?:[-_.]?post[-_.]?(\d*))?(?:[-_.]?dev[-_.]?(\d*))?(?:\+.*)?$",
    re.IGNORECASE,
)
_PRE = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2}


@dataclass(slots=True)
class Installed:
    version: str
    commit: str = ""
    branch: str = ""


def version_key(version: str) -> tuple[Any, ...]:
    """A sort key for PEP 440 versions (release, pre, post, dev); unknown text sorts first."""
    match = _PEP440.match(version.strip())
    if match is None:
        return ((-1,),)
    release = tuple(int(x) for x in match.group(1).split("."))
    while len(release) > 1 and release[-1] == 0:
        release = release[:-1]
    pre_tag, pre_n, post, dev = match.group(2), match.group(3), match.group(4), match.group(5)
    if pre_tag is None and post is None and dev is not None:
        pre: tuple[int, int] = (-1, 0)  # 1.0.dev1 < 1.0a1
    elif pre_tag is None:
        pre = (9, 0)
    else:
        pre = (_PRE[pre_tag.lower()], int(pre_n or 0))
    post_key = -1 if post is None else int(post or 0)
    dev_key = 1 << 30 if dev is None else int(dev or 0)
    return (release, pre, post_key, dev_key)


def newer(candidate: str, current: str) -> bool:
    return version_key(candidate) > version_key(current)


def installed(python: str | None = None, *, ask: bool = False) -> Installed:
    """The KaroX version and build of ``python``: this process's when None or the same
    interpreter, unless ``ask`` (after an install the running process is out of date)."""
    if not ask and _same_python(python):
        from karox6 import __version__

        build = _build_info()
        return Installed(__version__, build.get("commit", ""), build.get("branch", ""))
    code = (
        "import json, karox6\n"
        "try:\n from karox6 import _build as b; info = vars(b)\n"
        "except Exception:\n info = {}\n"
        "print(json.dumps({'version': karox6.__version__, 'commit': info.get('COMMIT', ''),"
        " 'branch': info.get('BRANCH', '')}))"
    )
    proc = _run([python or sys.executable, "-c", code], timeout=60)
    if proc.returncode != 0:
        return Installed("0")
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    return Installed(data["version"], data["commit"], data["branch"])


def _build_info() -> dict[str, str]:
    try:
        from karox6 import _build  # type: ignore[attr-defined]  # written into update builds
    except Exception:  # absent (a source tree or a wheel built otherwise) or unreadable
        return {}
    return {
        "commit": str(getattr(_build, "COMMIT", "")),
        "branch": str(getattr(_build, "BRANCH", "")),
    }


def from_checkout() -> bool:
    """KaroX runs from a source tree (a developer's checkout, the tests), not from an
    installed wheel: the background check stays off there."""
    package = Path(__file__).resolve().parent
    return not any(part in ("site-packages", "dist-packages") for part in package.parts)
