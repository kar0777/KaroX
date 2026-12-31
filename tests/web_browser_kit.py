"""Pages and calls of the browser tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from karox6.tools.base import ApprovalRequest, ToolContext, ToolResult
from karox6.tools.browser import find_browser
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell
from karox6.tools.web import BrowserTool


def ref(text: str, wanted: str) -> str:
    line = next(line for line in text.splitlines() if wanted in line)
    at = line.index(wanted)
    start = line.rindex("[", 0, at)
    return line[start + 1 : line.index("]", start)]


def context(workspace: Path) -> tuple[ToolContext, list[ApprovalRequest]]:
    asked: list[ApprovalRequest] = []

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request)
        return True

    return ToolContext(
        workspace=workspace,
        session_dir=workspace / "session",
        files=FileTracker(workspace),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    ), asked


COUNT = """<!doctype html><title>Count</title><body style="margin:0">
<button id="b" data-testid="more" style="position:absolute;left:0;top:0;width:200px;height:60px"
 onclick="n.textContent = +n.textContent + 1">More</button>
<button data-testid="low" style="position:absolute;left:0;top:1500px;width:200px;height:60px"
 onclick="n.textContent = 'low'">Low</button>
<p id="n" style="margin-top:80px">0</p><input id="text">
<script>const step = 1;</script><script src="part.js"></script></body>"""


def call_browser(
    tmp_path: Path, go: Any, *, looked_at: str = "", asked: list[Any] | None = None
) -> None:
    """Runs ``go(call)`` with a browser tool on a folder with a small page; what the tool
    asked the user ends up in ``asked``."""
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "count.html").write_text(COUNT, encoding="utf-8")
    (tmp_path / "part.js").write_text("window.part = 'first'", encoding="utf-8")
    ctx, questions = context(tmp_path)
    tool = BrowserTool(found, tmp_path / "home", looked_at=lambda: looked_at)

    async def call(**args: Any) -> ToolResult:
        return await tool.run(args, ctx)

    async def main() -> None:
        try:
            await go(call)
        finally:
            await tool.close()
            if asked is not None:
                asked.extend(questions)

    asyncio.run(main())
