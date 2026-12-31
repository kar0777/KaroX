"""What the replies of the MCP server say and leave out."""

from __future__ import annotations

import asyncio
import json
import subprocess

from tests.mcp_kit import call, finish, make_manager, tool
from tests.scripted import Turn

from karox6.mcp.protocol import LATEST, McpServer, fit_reply
from karox6.mcp.runs import REPLY_CAP, reply_text
from karox6.tools.base import ToolResult


def test_status_pages_big_replies(tmp_path):
    """No reply over REPLY_CAP: karox_status pages the events (the rest with since=next)
    and cuts final_text, saying how much was left out."""
    manager, _ = make_manager(tmp_path, [Turn(text="done")])
    server = McpServer(manager)

    async def go():
        run, _ = manager.start("t")
        await finish(manager, run.run_id)
        for _ in range(100):  # events as big as FIELD_CAP lets them be; newlines escape
            event = {"type": "notice", "i": manager._next(run), "text": "x\n" * 999}
            run.events.append({**event, "line": "y" * 400})
        run.final_text = "z" * 200_000
        total = manager._next(run)
        since, seen, pages = 0, [], 0
        while since < total and pages < 30:
            pages += 1
            result = await tool(
                server, "karox_status", run_id=run.run_id, since=since, detail="full"
            )
            assert len(result["content"][0]["text"]) <= REPLY_CAP
            view = result["structuredContent"]
            assert "cut" not in view  # paged, not cut by the last-resort guard
            seen += [e["i"] for e in view["events"]]
            if view["next"] < total:
                assert f"since={view['next']}" in view["more"]
            since = view["next"]
        assert seen == list(range(total))  # nothing skipped, nothing twice
        assert pages > 2
        assert view["final_text"].endswith("chars cut]")
        brief = await tool(server, "karox_status", run_id=run.run_id)
        assert len(brief["content"][0]["text"]) <= REPLY_CAP
        await manager.shutdown()

    asyncio.run(go())


def test_big_diff_is_cut_to_fit(tmp_path):
    manager, _ = make_manager(tmp_path, [Turn(text="done")])
    server = McpServer(manager)
    root = manager.root
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (root / "a.txt").write_text("one\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    (root / "a.txt").write_text('\t"quoted"\n' * 30_000)  # each escape doubles a character

    async def go():
        run, _ = manager.start("t")
        await finish(manager, run.run_id)
        result = await tool(server, "karox_diff", run_id=run.run_id, max_chars=200_000)
        assert len(result["content"][0]["text"]) <= REPLY_CAP
        diff = result["structuredContent"]
        assert diff["truncated"] is True
        assert "cut" not in diff
        left = diff["total_chars"] - len(diff["diff"])
        assert f"diff cut: {left} of" in diff["note"]
        assert "max_chars" not in diff["note"]  # more max_chars would not help
        small = (await tool(server, "karox_diff", run_id=run.run_id))["structuredContent"]
        assert len(small["diff"]) == 40_000
        assert "larger max_chars" in small["note"]
        await manager.shutdown()

    asyncio.run(go())


def test_fit_reply_cuts_the_largest_field():
    runs = [{"run_id": f"run-{i}", "task": "t" * 1000} for i in range(300)]
    fitted, text = fit_reply({"runs": runs, "note": "kept"})
    assert len(text) <= REPLY_CAP
    assert json.loads(text) == fitted
    assert fitted["runs"][-1]["run_id"] == "run-299"  # the oldest runs go first
    assert fitted["note"] == "kept"
    assert "runs: its first" in fitted["cut"]
    fitted, text = fit_reply({"final_text": "\x01" * 200_000})  # six characters each in JSON
    assert len(text) <= REPLY_CAP
    assert "final_text: its last" in fitted["cut"]
    small = {"a": 1}
    assert fit_reply(small) == (small, reply_text(small))


def test_brief_log_lines():
    from karox6.core import events as ev
    from karox6.core.digest import event_line

    calls = {}
    assert (
        event_line(
            ev.ToolStarted(call_id="1", name="bash", arguments='{"command": "pytest -q"}'), calls
        )
        is None
    )
    line = event_line(
        ev.ToolFinished(
            call_id="1", name="bash", is_error=False, output="..\n2 passed\n", duration_ms=1500
        ),
        calls,
    )
    assert line == "✓ bash pytest -q → 2 passed (1.5s)"
    assert calls == {}
    failed = event_line(
        ev.ToolFinished(
            call_id="9", name="read", is_error=True, output="no such file", duration_ms=3
        ),
        calls,
    )
    assert failed == "✗ read → no such file"
    assert event_line(ev.AssistantMessage(step=1, text="", tool_calls=[{}]), calls) is None
    assert event_line(ev.Notice(kind="wrap_up", text="..."), calls) == "note to the agent: wrap_up"


class NapTool:
    name = "nap"
    description = "sleeps a little"
    parameters = {"type": "object", "properties": {}}
    read_only = True

    async def run(self, args, ctx):
        await asyncio.sleep(0.3)
        return ToolResult("rested")


def test_brief_status_batches_until_the_run_ends(tmp_path):
    turns = [Turn(calls=[("nap", {})]), Turn(calls=[("nap", {})]), Turn(text="done")]
    manager, _ = make_manager(tmp_path, turns, extra_tools=[NapTool()])

    async def go():
        run, _ = manager.start("rest twice")
        short = await manager.status(run.run_id, wait_s=0.2, detail="brief")
        assert short["status"] == "running"  # the wait ran out first
        started = asyncio.get_running_loop().time()
        view = await manager.status(run.run_id, since=short["next"], wait_s=10, detail="brief")
        assert asyncio.get_running_loop().time() - started < 5  # woke when the run ended
        assert view["status"] == "completed"
        assert [line for line in view["log"] if line.startswith("✓ nap")]
        assert view["log"][-1] == "finished: completed"
        await manager.shutdown()

    asyncio.run(go())


FAKE_KEY = "sk-proj-" + "FAKE0fake" * 5  # fake: masked as an API key


def test_replies_mask_secrets(tmp_path):
    """Everything a client reads goes through the redactor: events, final text, diff,
    in both the text and structuredContent; a server without one sends it as it is."""
    turns = [Turn(calls=[("read", {"file_path": ".env"})]), Turn(text=f"The key is {FAKE_KEY}")]
    manager, _ = make_manager(tmp_path, turns)
    root = manager.root
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (root / ".env").write_text("DB_PASSWORD=old0fake0pass\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    (root / ".env").write_text(f"DB_PASSWORD=fake0pass0\nOPENAI_API_KEY={FAKE_KEY}\n")
    server = McpServer(manager)
    plain = McpServer(manager, redactor=None)
    leaks = (FAKE_KEY, "fake0pass0", "old0fake0pass")

    async def go():
        run, _ = manager.start("look at .env")
        await finish(manager, run.run_id)
        replies = [
            await tool(server, "karox_status", run_id=run.run_id, detail="full"),
            await tool(server, "karox_status", run_id=run.run_id),
            await tool(server, "karox_diff", run_id=run.run_id),
        ]
        for result in replies:
            text = result["content"][0]["text"]
            assert json.loads(text) == result["structuredContent"]
            assert "[secret removed: " in text
            for leak in leaks:
                assert leak not in text
        status, _, diff = (r["structuredContent"] for r in replies)
        assert status["final_text"] == "The key is [secret removed: API key]"
        assert "+DB_PASSWORD=[secret removed: password]" in diff["diff"]
        assert "-DB_PASSWORD=[secret removed: password]" in diff["diff"]
        raw = await tool(plain, "karox_status", run_id=run.run_id, detail="full")
        assert FAKE_KEY in raw["content"][0]["text"]
        assert "DB_PASSWORD=fake0pass0" in raw["content"][0]["text"]  # the read's output
        said = await call(server, "initialize", {"protocolVersion": LATEST})
        assert "[secret removed: ...]" in said["result"]["instructions"]
        said = await call(plain, "initialize", {"protocolVersion": LATEST})
        assert "secret removed" not in said["result"]["instructions"]
        await manager.shutdown()

    asyncio.run(go())
