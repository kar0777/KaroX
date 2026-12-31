"""Slow work the chat shows while it goes on, and the chat that has no model yet."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class Job:
    """Slow work a command started (an update, the bridge, a provider's model list): the
    activity line shows it with a spinner and its time instead of a silent wait."""

    label: str  # "checking for updates"
    started: float
    phase: str = ""  # its latest step, shown instead of the label when set


class NoModelYet(Exception):
    """The chat runs without a model (the first start chose /bridge only): a task or a
    command that needs the agent says how to add one instead of failing."""
