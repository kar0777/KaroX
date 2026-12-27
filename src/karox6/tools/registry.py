"""The default tool set."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from karox6.tools.base import Tool
from karox6.tools.fs import EditTool, ReadTool, WriteTool
from karox6.tools.jobs import JobKillTool, JobListTool, JobOutputTool
from karox6.tools.search import GlobTool, GrepTool
from karox6.tools.shell import ShellInfo, ShellTool
from karox6.tools.todo import TodoTool


def build_tools(
    shell: ShellInfo,
    *,
    apply_patch: bool = False,
    home: Path | None = None,
    page_tests: bool = False,
) -> list[Tool]:
    tools: list[Tool] = [
        ShellTool(shell),
        ReadTool(),
        WriteTool(),
        EditTool(),
        GlobTool(),
        GrepTool(),
        TodoTool(),
        JobOutputTool(),
        JobListTool(),
        JobKillTool(),
    ]
    if apply_patch:
        from karox6.tools.apply_patch import ApplyPatchTool

        tools.insert(4, ApplyPatchTool())
    from karox6.tools.browser import PageScreenshotTool, find_browser

    browser = find_browser()  # file checks only; KAROX_BROWSER=0 turns the tool off
    if browser:
        from karox6.settings import default_home
        from karox6.tools.web import BrowserTool

        shots = PageScreenshotTool(browser)
        tools.append(shots)
        tools.append(
            BrowserTool(
                browser,
                home or default_home(),
                page_tests=page_tests,
                looked_at=lambda: shots.looked_at,
            )
        )
    if sys.platform == "win32" and os.environ.get("KAROX_DESKTOP", "").strip() != "0":
        from karox6.tools.desktop import DesktopTool

        tools.append(DesktopTool())
    return tools
