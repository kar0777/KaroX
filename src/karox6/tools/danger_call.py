"""One command as the rules see it, and what a rule answers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DangerMatch:
    rule: str
    label: str
    reason: str


@dataclass(frozen=True)
class Call:
    """One command as a rule sees it."""

    args: list[str]
    name: str
    shell: str
    cwd: str
    depth: int
    producer: list[str]  # the command whose output it reads
    outputs: Sequence[str]
    herestrings: Sequence[str]


def match(rule: str, target: str) -> DangerMatch:
    label = rule.replace(".", ": ").replace("-", " ")
    return DangerMatch(rule, label, f"The command may cause catastrophic damage to {target!r}.")


def basename(value: str) -> str:
    name = value.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(?:exe|cmd|bat)$", "", name)
