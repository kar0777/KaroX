"""Calls of the file tools."""

from __future__ import annotations

import asyncio

from karox6.tools.edit import EditTool
from karox6.tools.fs import ReadTool


def call(tool, ctx, **args):
    return asyncio.run(tool.run(args, ctx))


def read(ctx, **args):
    return call(ReadTool(), ctx, file_path="file", **args)


def edit(ctx, old, new, **args):
    return call(EditTool(), ctx, file_path="file", old_string=old, new_string=new, **args)
