"""``karox mcp``: KaroX as an MCP server."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from karox6 import cli_session
from karox6.cli_interrupts import run_async


def mcp(args: argparse.Namespace, parser: argparse.ArgumentParser, argv: list[str]) -> int:
    from karox6.mcp.tunnel import TunnelError

    if not args.model and not args.direct:
        parser.error("--model is required (or set KAROX_MODEL), unless --direct")
    if args.supervise:
        if args.http is None:
            parser.error("--supervise needs --http PORT")
        try:
            return _supervise(argv)
        except OSError as exc:
            sys.stderr.write(f"karox mcp: {exc}\n")
            return 2
    try:
        run_async(_mcp_async(args))
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, TunnelError) as exc:
        sys.stderr.write(f"karox mcp: {exc}\n")
        return 2
    return 0


def _supervise(argv: list[str]) -> int:
    """Run `karox mcp` with these arguments as a child and restart it when it dies. The
    environment passes through unchanged: the child reads (and drops) the token itself."""
    from karox6.mcp.supervise import Supervisor, without_flag

    first = [sys.executable, "-m", "karox6", *without_flag(argv, "--supervise")]
    # A restart keeps the token the first start made instead of replacing it again.
    again = without_flag(first, "--new-token")
    return Supervisor(first, restart_command=again).run()


async def _mcp_async(args: argparse.Namespace) -> None:
    import asyncio

    from karox6.mcp.direct import DirectTools
    from karox6.mcp.oauth import OAuth
    from karox6.mcp.protocol import McpServer
    from karox6.mcp.redact import Redactor
    from karox6.mcp.runs import RunManager
    from karox6.mcp.stdio import serve_stdio
    from karox6.mcp.transport import DEFAULT_ORIGINS, HttpMcp
    from karox6.mcp.tunnel import Tunnel
    from karox6.settings import default_home

    def prepare() -> tuple[Path, Path, Redactor | None]:
        home = (args.home or default_home()).expanduser().resolve()
        root = (args.root or Path.cwd()).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"root {root} is not a directory")
        if args.tunnel and args.http is None:
            raise ValueError("--tunnel needs --http PORT (the tunnel forwards to it)")
        # Taken now: the key and token variables leave the environment below, but their
        # values can still turn up in files and command output.
        redactor = None if args.no_redact else Redactor.from_env()
        if redactor is not None and args.api_key_env and os.environ.get(args.api_key_env):
            redactor.add(os.environ[args.api_key_env], f"${args.api_key_env}")
        return home, root, redactor

    home, root, redactor = prepare()
    tunnel: Tunnel | None = None
    keeper: asyncio.Task[None] | None = None
    provider: Any = None
    mcp_handles: list[Any] = []
    backend: RunManager | DirectTools
    if args.direct:
        # No model to call, but the key still leaves the environment: shell output goes
        # back to the client.
        if args.api_key_env:
            os.environ.pop(args.api_key_env, None)
        backend = DirectTools(
            root,
            home=home,
            any_path=args.any_cwd,
            approval_mode=args.approve_dangerous,
            screenshot=not args.no_screenshot,
            browser=not args.no_browser,
            desktop=not args.no_desktop,
        )
        server = McpServer(direct=backend, redactor=redactor)
    else:
        provider = cli_session.provider(args)
        mcp_tools, mcp_handles = await cli_session.mcp_tools(args, home)
        backend = RunManager(
            lambda ws: cli_session.session_config(args, ws, home, stream_deltas=False),
            lambda: provider,
            root=root,
            any_workspace=args.any_cwd,
            approval_mode=args.approve_dangerous,
            approval_timeout_s=args.approval_timeout,
            extra_tools=mcp_tools,
        )
        server = McpServer(backend, redactor=redactor)

    try:
        if args.http is None:
            await serve_stdio(server)
            return
        host, _, port = args.http.rpartition(":")
        host = host or "127.0.0.1"
        token, kept = _http_token(args, home)
        if redactor is not None:
            redactor.add(token, "KaroX access token")
        origins = [*DEFAULT_ORIGINS, *args.allow_origin]

        def note(line: str) -> None:
            sys.stderr.write(f"karox mcp: {line}\n")
            sys.stderr.flush()

        # OAuth sign-in for clients that require it (ChatGPT's connector form defaults to
        # it); the token-in-URL access keeps working beside it.
        oauth = OAuth(home / "mcp" / "oauth.json", on_event=lambda s: note(f"sign-in: {s}"))
        http = HttpMcp(server, token=token, allowed_origins=origins, oauth=oauth, access_log=note)
        listener = await http.start(host, int(port))
        bound = listener.sockets[0].getsockname()[1]
        shown = host if host not in ("0.0.0.0", "::") else "127.0.0.1"
        # A token the user chose is not echoed (stderr often ends up in logs).
        path_token = token if kept else f"<${args.token_env}>"

        def announce() -> None:
            where = "public internet" if tunnel and tunnel.public else "your tailnet"
            mode = "  direct tools" if args.direct else ""
            sys.stderr.write(
                f"KaroX MCP (Streamable HTTP) on http://{shown}:{bound}/mcp  root={root}{mode}\n"
                + (
                    f"  Connector URL ({where}, Tailscale): {tunnel.url}/mcp/{path_token}\n"
                    f"  OAuth URL: {tunnel.url}/mcp\n"
                    f"  Approval code: {oauth.pin}\n"
                    "  Paste the connector URL into ChatGPT or Claude with no authentication,\n"
                    "  or the OAuth URL with OAuth and type the approval code when asked.\n"
                    if tunnel
                    else "  URL for clients that only take a URL (ChatGPT connector, behind an\n"
                    f"  HTTPS tunnel): http://{shown}:{bound}/mcp/{path_token}\n"
                )
                + "  or send 'Authorization: Bearer <token>' to /mcp. Keep the token secret.\n"
                + (
                    f"  The token is kept in {kept} and stays the same across restarts;\n"
                    "  --new-token replaces it (the old URL then stops working).\n"
                    if kept
                    else ""
                )
            )
            sys.stderr.flush()

        async with listener:
            if args.tunnel:
                tunnel = await _open_tunnel(bound, host, public=args.tunnel == "tailscale")
                keeper = asyncio.ensure_future(_keep_tunnel(tunnel))
                # published under a path (port 443 shared with another site): links the
                # server hands out must carry it
                http.mount = oauth.prefix = urlsplit(tunnel.url).path.rstrip("/")
            announce()
            await asyncio.Event().wait()
    finally:
        if keeper is not None:
            keeper.cancel()
            await asyncio.wait([keeper])
        # Waits for a keep still running in its thread.
        if tunnel is not None and (left := await asyncio.to_thread(tunnel.stop)):
            print(f"karox mcp: {left}", file=sys.stderr, flush=True)
        await backend.shutdown()
        if provider is not None:
            await provider.aclose()
        await cli_session.close_mcp(mcp_handles)


async def _open_tunnel(port: int, host: str, *, public: bool) -> Any:
    """open_tailscale in a thread; a Ctrl+C meanwhile waits for it and removes the route
    it may still have created, so no public route outlives KaroX."""
    import asyncio

    from karox6.mcp.tunnel import open_tailscale

    opening = asyncio.ensure_future(
        asyncio.to_thread(open_tailscale, port, public=public, local_host=host)
    )
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            late = await asyncio.wait_for(asyncio.shield(opening), 90)
            await asyncio.to_thread(late.stop)
        raise


async def _keep_tunnel(tunnel: Any, interval: float = 30.0) -> None:
    """Put the tunnel route back whenever it vanished (checked every ``interval`` s). A
    message is printed once, not every round, while the same problem persists."""
    import asyncio

    last: str | None = None
    while True:
        await asyncio.sleep(interval)
        line = await asyncio.to_thread(tunnel.keep)
        if line and line != last:
            sys.stderr.write(f"karox mcp: {line}\n")
            sys.stderr.flush()
        last = line


def _http_token(args: argparse.Namespace, home: Path) -> tuple[str, Path | None]:
    """The HTTP access token, and the file it is kept in (None: it came from the
    environment and is neither saved nor printed)."""
    from karox6.mcp.transport import saved_token

    # Taken out of the environment, so the agent's commands cannot read it.
    given = os.environ.pop(args.token_env, None) if args.token_env else None
    if given:
        return given, None
    path = home / "mcp" / "http-token"
    return saved_token(path, renew=args.new_token), path
