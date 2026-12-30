"""Old big tool results shortened to an excerpt that names the file with the whole text.

Each request sends the whole conversation again, so a long result is paid for in every later
step although the model rarely looks at it twice. Shortening one costs something too: the text
behind it is no longer in the provider's cache. It is done only where the first outweighs the
second (after SoL-Pi's ObservationPack, arXiv 2609.20519).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from karox6.context.spill import limit_output, write_spill
from karox6.core.messages import Message

BIG = 6_000  # characters
EXCERPT = 1_200
WHOLE_FOR = 2  # requests that carry a result whole
CACHED = 0.1  # price of a cached token against a new one; dearer at some providers, never at ours
TOOLS = frozenset({"bash", "pwsh", "read", "grep", "glob", "job_output"})


def fold(messages: list[Message], spill_dir: Path) -> int:
    """Shorten the old results that are worth it, in place; the characters saved."""
    old: list[tuple[int, int, int]] = []  # place, characters to save, characters behind it
    behind = replies = 0
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        size = len(m.content) + len(m.reasoning or "") + sum(len(c.arguments) for c in m.tool_calls)
        if replies >= WHOLE_FOR and m.name in TOOLS and size > BIG and "rules" not in m.meta:
            old.append((i, size - EXCERPT, behind))
        behind += size
        replies += m.role == "assistant"
    # As many requests are expected to follow as were made so far.
    best = saved = count = 0
    worth = 0.0
    for n, (_, gain, after) in enumerate(old, 1):
        saved += gain
        net = CACHED * saved * replies - (1 - CACHED) * (after - saved + gain)
        if net > worth:
            worth, best, count = net, n, saved
    for i, _, _ in old[:best]:
        m = messages[i]
        path = m.meta.get("spill_path") or write_spill(spill_dir, m.name or "", m.content)
        if path is None:
            continue
        text, _ = limit_output(
            m.content, spill_dir=spill_dir, name="", max_chars=EXCERPT, full_path=Path(path)
        )
        messages[i] = replace(m, content=text)
    return count
