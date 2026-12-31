"""Calls of the shell tool."""

from __future__ import annotations

import asyncio
import shlex
import sys

from karox6.tools.shell import ShellTool


def python(code):
    return f"{shlex.quote(sys.executable.replace(chr(92), '/'))} -c {shlex.quote(code)}"


def shell(ctx, **args):
    return asyncio.run(ShellTool(ctx.shell).run(args, ctx))
