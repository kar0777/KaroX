"""Syntax check after an edit, done by KaroX without the model: a Python, JSON or TOML file
that parsed before the edit and no longer does gets one line naming the error, so the model
does not find it only through a failing test run.

A file that did not parse before the edit (another Python version's syntax, a template) is
left alone: the check reports only what the edit broke.
"""

from __future__ import annotations

import ast
import json
import sys
import tomllib
import warnings
from pathlib import Path


def _error(suffix: str, text: str) -> str | None:
    """The parse error of ``text`` as one line, None when it parses."""
    text = text.removeprefix("\ufeff")
    try:
        if suffix in {".py", ".pyi"}:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # invalid escape sequences and the like
                # bytes: Python reads a coding cookie and a BOM as it does from a file
                ast.parse(text.encode("utf-8", "surrogateescape"))
        elif suffix == ".json":
            json.loads(text)
        elif suffix == ".toml":
            tomllib.loads(text)
        else:
            return None
    except SyntaxError as exc:
        where = f"line {exc.lineno}" if exc.lineno else "?"
        return f"{type(exc).__name__} at {where}: {exc.msg}"
    except json.JSONDecodeError as exc:
        return f"invalid JSON at line {exc.lineno}: {exc.msg}"
    except tomllib.TOMLDecodeError as exc:
        return f"invalid TOML: {exc}"
    except (ValueError, RecursionError, MemoryError):
        return None
    return None


def syntax_note(path: Path, before: str | None, after: str, shown: str) -> str:
    """One line when the edit broke the file's syntax, else ""."""
    suffix = path.suffix.lower()
    if suffix not in {".py", ".pyi", ".json", ".toml"}:
        return ""
    if before is None and suffix not in {".py", ".pyi"}:
        return ""  # a new JSON/TOML file may be a deliberately broken fixture
    if before is not None and _error(suffix, before) is not None:
        return ""
    error = _error(suffix, after)
    if error is None:
        return ""
    if before is None:  # a new file: perhaps syntax newer than KaroX's own Python
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        return f"\n[KaroX syntax check: {shown} does not parse (Python {version}): {error}.]"
    return f"\n[KaroX syntax check: {shown} no longer parses: {error}.]"
