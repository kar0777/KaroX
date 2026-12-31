"""KaroX as an MCP server: runs, approvals, limits."""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest
from tests.mcp_kit import call, make_manager, tool
from tests.scripted import ApprovalTool, ScriptedProvider, Turn

from karox6.core.config import SessionConfig
from karox6.mcp.protocol import McpServer
from karox6.mcp.runs import RunManager
from karox6.mcp.stdio import serve_lines
from karox6.mcp.tool_specs import TOOLS


def test_initialize_list_ping(tmp_path):
    manager, _ = make_manager(tmp_path, [])
    server = McpServer(manager)

    async def go():
        init = await call(server, "initialize", {"protocolVersion": "2025-06-18"})
        assert init["result"]["protocolVersion"] == "2025-06-18"
        assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}
        old = await call(server, "initialize", {"protocolVersion": "1999-01-01"})
        assert old["result"]["protocolVersion"] == "2025-06-18"
        listed = await call(server, "tools/list")
        names = {t["name"] for t in listed["result"]["tools"]}
        assert names == {t["name"] for t in TOOLS}
        assert (await call(server, "ping"))["result"] == {}
        missing = await call(server, "nope")
        assert missing["error"]["code"] == -32601
        note = await server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert note is None

    asyncio.run(go())


def test_run_to_completion_and_idempotency(tmp_path):
    manager, providers = make_manager(tmp_path, [Turn(text="all done")])
    server = McpServer(manager)

    async def go():
        started = await tool(server, "karox_run", task="say hi", request_id="req-1")
        data = started["structuredContent"]
        run_id = data["run_id"]
        again = await tool(server, "karox_run", task="say hi", request_id="req-1")
        assert again["structuredContent"]["run_id"] == run_id
        assert again["structuredContent"]["duplicate"] is True
        status, since, seen = {"status": "running"}, 0, []
        for _ in range(50):
            status = (
                await tool(
                    server,
                    "karox_status",
                    run_id=run_id,
                    since=since,
                    wait_seconds=2,
                    detail="full",
                )
            )["structuredContent"]
            seen += status["events"]
            since = status["next"]
            if status["status"] != "running":
                break
        assert status["status"] == "completed"
        assert status["final_text"] == "all done"
        assert seen[0]["type"] == "run_started"
        assert seen[-1]["type"] == "run_finished"
        assert [e["i"] for e in seen] == list(range(len(seen)))
        tail = await tool(server, "karox_status", run_id=run_id, since=status["next"])
        assert tail["structuredContent"]["log"] == []
        log = (await tool(server, "karox_status", run_id=run_id))["structuredContent"]["log"]
        assert log[0].startswith("started (session ")
        assert log[-2:] == ["says: all done", "finished: completed"]
        assert (
            "events" not in (await tool(server, "karox_status", run_id=run_id))["structuredContent"]
        )
        bad = await tool(server, "karox_status", run_id=run_id, detail="everything")
        assert bad["isError"] is True
        runs = (await tool(server, "karox_runs"))["structuredContent"]["runs"]
        assert [r["run_id"] for r in runs] == [run_id]
        await manager.shutdown()

    asyncio.run(go())
    assert len(providers) == 1  # the duplicate call never built a second session


def test_approval_flow(tmp_path):
    turns = [Turn(calls=[("danger", {})]), Turn(text="finished")]
    providers = []

    def config(ws):
        return SessionConfig(model="test", workspace=ws, home=tmp_path / "home")

    def provider():
        providers.append(ScriptedProvider(list(turns)))
        return providers[-1]

    root = tmp_path / "root"
    root.mkdir()
    manager = RunManager(config, provider, root=root)
    server = McpServer(manager)

    async def go():
        # inject the approval-asking tool into the session the manager builds
        run, _ = manager.start("do it")
        run.session.tools.append(ApprovalTool())
        run.session.tool_map["danger"] = run.session.tools[-1]
        pending, since = [], 0
        for _ in range(50):
            status = await manager.status(run.run_id, since=since, wait_s=1)
            since = status["next"]
            pending = status["pending_approvals"]
            if pending:
                break
        assert pending
        assert pending[0]["command"] == "rm -rf build"
        answer = await tool(
            server,
            "karox_approve",
            run_id=run.run_id,
            approval_id=pending[0]["approval_id"],
            approve=False,
        )
        assert answer["structuredContent"]["resolved"] is True
        for _ in range(50):
            status = await manager.status(run.run_id, since=since, wait_s=1)
            since = status["next"]
            if status["status"] != "running":
                break
        assert status["status"] == "completed"
        tool_results = [m for m in run.session.messages if m.role == "tool"]
        assert "denied" in tool_results[0].content
        stale = manager.approve(run.run_id, pending[0]["approval_id"], True)
        assert stale["resolved"] is False

    asyncio.run(go())


def test_errors_and_workspace_guard(tmp_path):
    manager, _ = make_manager(tmp_path, [Turn(text="x")])
    server = McpServer(manager)
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    async def go():
        bad = await tool(server, "karox_run", task="t", cwd=str(outside))
        assert bad["isError"] is True
        assert "outside the server root" in bad["content"][0]["text"]
        unknown = await tool(server, "karox_status", run_id="run-404")
        assert unknown["isError"] is True
        # After a restart every old run id is unknown: the model is told why and what to do.
        text = unknown["content"][0]["text"]
        for hint in ("restarted", "on disk", "karox_run", "karox_diff", "session_id"):
            assert hint in text
        for name in ("karox_diff", "karox_cancel", "karox_approve", "karox_files"):
            args = {"run_id": "run-404", "approval_id": "a", "approve": True}
            reply = await tool(server, name, **args)
            assert "restarted" in reply["content"][0]["text"], name
        huge = await tool(server, "karox_status", run_id="r" * 1_000_000)
        assert len(huge["content"][0]["text"]) < 1000
        missing_arg = await tool(server, "karox_status")
        assert missing_arg["isError"] is True
        reply = await call(server, "tools/call", {"name": "karox_nope", "arguments": {}})
        assert reply["error"]["code"] == -32602

    asyncio.run(go())


def test_cancel_and_diff(tmp_path):
    manager, _ = make_manager(
        tmp_path, [Turn(calls=[("bash", {"command": "sleep 30", "timeout": 60000})])]
    )
    server = McpServer(manager)
    root = manager.root
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (root / "a.txt").write_text("one\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    (root / "a.txt").write_text("two\n")
    (root / "new.txt").write_text("new\n")

    async def go():
        run, _ = manager.start("long")
        await asyncio.sleep(0.2)
        cancelled = (await tool(server, "karox_cancel", run_id=run.run_id))["structuredContent"]
        assert cancelled["status"] == "cancelled"
        diff = (await tool(server, "karox_diff", run_id=run.run_id))["structuredContent"]
        assert diff["git"] is True
        assert "+two" in diff["diff"]
        assert "new.txt" in diff["untracked"]
        files = (await tool(server, "karox_files", run_id=run.run_id))["structuredContent"]
        assert files["files"] == []  # only files this session wrote count
        await manager.shutdown()

    asyncio.run(go())


def test_busy_workspace_is_refused(tmp_path):
    manager, _ = make_manager(
        tmp_path, [Turn(calls=[("bash", {"command": "sleep 30", "timeout": 60000})])]
    )

    async def go():
        manager.start("first")
        with pytest.raises(Exception, match="still working"):
            manager.start("second")
        await manager.shutdown()

    asyncio.run(go())


def test_client_cancels_a_long_poll(tmp_path):
    """notifications/cancelled ends that client's request (no answer); the run goes on."""
    manager, _ = make_manager(
        tmp_path, [Turn(calls=[("bash", {"command": "sleep 30", "timeout": 60000})])]
    )
    server = McpServer(manager)
    out = []

    async def write(payload):
        out.append(payload)

    def message(rid, **arguments):
        params = {"name": "karox_status", "arguments": arguments}
        return {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params}

    def cancel(rid):
        params = {"requestId": rid, "reason": "user pressed Esc"}
        return {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params}

    async def go():
        run, _ = manager.start("long")
        poll = asyncio.create_task(
            server.handle(message(7, run_id=run.run_id, wait_seconds=30), peer="a")
        )
        await asyncio.sleep(0.2)
        assert await server.handle(cancel(7), peer="b") is None  # another client's ids
        assert await server.handle(cancel("7"), peer="a") is None  # a different id
        await asyncio.sleep(0.2)
        assert not poll.done()
        await server.handle(cancel(7), peer="a")
        assert await asyncio.wait_for(poll, 2) is None

        async def lines():
            yield json.dumps(message("p", run_id=run.run_id, wait_seconds=30)).encode()
            await asyncio.sleep(0.2)
            yield json.dumps(cancel("p")).encode()
            yield json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode()

        await asyncio.wait_for(serve_lines(server, lines(), write), 5)
        assert run.running
        await manager.shutdown()

    asyncio.run(go())
    assert out == [{"jsonrpc": "2.0", "id": 2, "result": {}}]
    assert server._in_flight == {}


def test_a_cancelled_karox_cancel_gets_no_answer(tmp_path):
    """karox_cancel waits for the run to stop; that wait must not swallow the client's
    cancellation of the karox_cancel request itself."""
    manager, _ = make_manager(
        tmp_path, [Turn(calls=[("bash", {"command": "sleep 30", "timeout": 60000})])]
    )
    server = McpServer(manager)

    async def go():
        run, _ = manager.start("long")
        await asyncio.sleep(0.3)  # the command is running
        params = {"name": "karox_cancel", "arguments": {"run_id": run.run_id}}
        request = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params}
        pending = asyncio.create_task(server.handle(request))
        for _ in range(3):
            await asyncio.sleep(0)
        cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled"}
        await server.handle({**cancel, "params": {"requestId": 9}})
        reply = await asyncio.wait_for(pending, 10)
        await manager.shutdown()
        return reply

    assert asyncio.run(go()) is None


def test_run_guards(tmp_path, monkeypatch):
    from karox6.mcp import runs as runs_module

    monkeypatch.setattr(runs_module, "MAX_RUNS", 2)
    manager, _ = make_manager(tmp_path, [Turn(text="ok")])
    server = McpServer(manager)

    async def finish(run_id):
        since = 0
        for _ in range(50):
            view = await manager.status(run_id, since=since, wait_s=1)
            since = view["next"]
            if view["status"] != "running":
                return view
        raise AssertionError("run did not finish")

    async def go():
        for bad in ({"detail": "loud"}, {"wait_seconds": "soon"}):
            refused = await tool(server, "karox_run", task="zero", **bad)
            assert refused["isError"] is True
        assert manager.list() == []  # a refused call starts nothing
        first = (await tool(server, "karox_run", task="one", request_id="r1"))["structuredContent"]
        reused = await tool(server, "karox_run", task="two", request_id="r1")
        assert reused["isError"] is True
        assert "another task" in reused["content"][0]["text"]
        nan = await tool(server, "karox_status", run_id=first["run_id"], wait_seconds="nan")
        assert "isError" not in nan
        huge = await tool(server, "karox_status", run_id=first["run_id"], since=float("inf"))
        assert huge["isError"] is True
        await finish(first["run_id"])
        travel = await tool(server, "karox_run", task="t", session_id="../../outside")
        assert travel["isError"] is True
        assert "no session" in travel["content"][0]["text"]
        for task in ("two", "three"):
            run, _ = manager.start(task)
            await finish(run.run_id)
        assert first["run_id"] not in manager.runs  # the oldest finished run was forgotten
        assert "r1" not in manager.by_request
        assert len(manager.runs) == 2
        await manager.shutdown()

    asyncio.run(go())


def test_cancelling_the_stdio_server_ends_its_open_requests():
    """SIGTERM during a long poll: the request must not go on and write to a closed pipe."""
    ended = []

    class Slow:
        async def handle(self, message, peer=""):
            try:
                await asyncio.sleep(30)
            finally:
                ended.append(message["id"])

    async def lines():
        yield b'{"id": 1}'
        await asyncio.sleep(30)

    async def go():
        task = asyncio.create_task(serve_lines(Slow(), lines(), print))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ended == [1]

    asyncio.run(go())
