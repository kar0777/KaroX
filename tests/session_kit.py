"""Helpers of the tests of the agent loop."""

from __future__ import annotations

import asyncio

from karox6.core.config import SessionConfig
from karox6.core.events import RunFinished
from karox6.core.messages import Message, ToolCall
from karox6.tools.base import ToolResult


def config(tmp_path, **kwargs):
    return SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home", **kwargs)


def run(session, prompt="task"):
    async def collect():
        return [event async for event in session.run(prompt)]

    return asyncio.run(collect())


def finish(events):
    assert isinstance(events[-1], RunFinished)
    return events[-1]


def results(session):
    return [m for m in session.messages if m.role == "tool"]


class RecordingTool:
    description = "record execution"
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    }

    def __init__(self, name, read_only, trace):
        self.name, self.read_only, self.trace = name, read_only, trace

    async def run(self, args, ctx):
        value = args["value"]
        self.trace.append(("start", value))
        await asyncio.sleep(0.02 if value != "a" else 0.04)
        self.trace.append(("end", value))
        return ToolResult(value)


def calls(*ids):
    return Message("assistant", "", tool_calls=[ToolCall(i, "bash", "{}") for i in ids])
