"""Windows of the desktop tests."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop only")


def node(kind, name="", *children, rid=(), **props):
    """A stand-in for a UI Automation element (no COM)."""
    codes = {
        "value": 30045,
        "has_value": 30043,
        "toggle": 30086,
        "has_toggle": 30041,
        "invoke": 30031,
        "password": 30019,
        "disabled": 30010,
        "text": -1,
        "offscreen": 30022,
    }
    values = {codes[k]: v for k, v in props.items()}
    if "disabled" in props:
        values[30010] = False
    return SimpleNamespace(
        kind=kind,
        name=name,
        rid=rid,
        rect=(0, 0, 10, 10),
        props=values,
        children=list(children),
        prop=values.get,
    )
