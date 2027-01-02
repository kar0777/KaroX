"""From the command line's options to a session: its config, provider and MCP tools."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def session_config(
    args: argparse.Namespace, workspace: Path, home: Path, *, stream_deltas: bool
) -> Any:
    from karox6.core.config import SessionConfig
    from karox6.core.messages import Price

    price = None
    if args.price_input is not None and args.price_output is not None:
        price = Price(args.price_input, args.price_output, args.price_cached)
    elif _positive(args.max_cost) is not None:
        raise ValueError("--max-cost needs --price-input and --price-output")
    extra_body: dict[str, Any] = {}
    if args.extra_body:
        loaded = json.loads(args.extra_body)
        if not isinstance(loaded, dict):
            raise ValueError("--extra-body must be a JSON object")
        extra_body = loaded
    system_prompt = None
    if args.system_prompt_file:
        system_prompt = args.system_prompt_file.read_text(encoding="utf-8-sig")
    from karox6.effort import resolve_effort

    model_efforts = getattr(args, "model_efforts", {}) or {}
    provider_name = args.provider or default_provider(args.model, args.base_url)
    effort, note = resolve_effort(
        args.reasoning_effort, provider_name, args.model, model_efforts, args.base_url
    )
    if note and getattr(args, "command", None) == "run":
        sys.stderr.write(f"karox: {note}\n")
    return SessionConfig(
        model=args.model,
        provider_name=args.provider,
        workspace=workspace,
        home=home,
        max_steps=_positive(args.max_steps),  # 0 or less: no limit
        max_seconds=_positive(args.max_seconds),  # 0: no limit, as for --max-steps
        max_cost_usd=_positive(args.max_cost),
        max_output_tokens=args.max_output_tokens,
        context_window=args.context_window,
        context_limit=args.context_limit,
        compact_at_tokens=args.compact_at,
        temperature=args.temperature,
        reasoning_effort=effort,
        effort_chosen=args.reasoning_effort is not None,
        model_efforts=model_efforts,
        price=price,
        apply_patch=args.apply_patch,
        replay_reasoning=args.replay_reasoning,
        snapshot_on_finish=not args.no_snapshot,
        stream_deltas=stream_deltas,
        extra_body=extra_body,
        system_prompt=system_prompt,
        system_append=args.append_system_prompt,
        subagents=args.subagents,
        progress_guard=args.progress_guard,
        skills=skills_on(args),
        hooks=_hooks_on(args),
        final_check=args.final_check,
        memory=args.memory,
    )


def skills_on(args: argparse.Namespace) -> bool:
    from karox6.skills import enabled

    return enabled(getattr(args, "skills", None))


def _hooks_on(args: argparse.Namespace) -> bool:
    from karox6.hooks import enabled

    return enabled(getattr(args, "hooks", None))


def _positive[N: (int, float)](value: N | None) -> N | None:
    return value if value is not None and value > 0 else None


def default_provider(model: str | None, base_url: str | None) -> str:
    """The native Messages API for Claude models on Anthropic's own endpoint: it keeps signed
    thinking blocks across turns (the OpenAI-compatible path drops them, which measured ~1.7x
    the output tokens per call). Everything else defaults to the OpenAI-compatible protocol."""
    url = urlsplit(base_url or "")
    native = not base_url or (url.hostname == "api.anthropic.com" and url.path.rstrip("/") == "")
    if native and (model or "").lower().startswith("claude"):
        return "anthropic"
    return "openai-chat"


def provider(args: argparse.Namespace) -> Any:
    from karox6.credentials import env_key
    from karox6.providers import make_provider

    # Read the key once, then drop it: the agent's shell commands (and their output in
    # transcripts) inherit this process's environment.
    present = args.api_key_env and os.environ.get(args.api_key_env)
    api_key = env_key(args.api_key_env) if present else None
    if not api_key:  # the key the chat's setup saved (`/key`), if any
        from karox6.credentials import load_key
        from karox6.settings import default_home

        home = (args.home or default_home()).expanduser()
        api_key = load_key(home, getattr(args, "saved_key", None) or "")
    return make_provider(
        args.provider or default_provider(args.model, args.base_url),
        base_url=args.base_url,
        api_key=api_key,
        window=args.context_window,
        timeout_s=args.request_timeout,
        stream=not args.no_sse,
    )


async def mcp_tools(
    args: argparse.Namespace, home: Path, *, warn: Callable[[str], object] | None = None
) -> tuple[list[Any], list[Any]]:
    """Tools of the configured external MCP servers (none unless a config exists)."""
    if args.no_mcp:
        return [], []
    from karox6 import plugins

    path: Path | None = args.mcp_config or home / "mcp.json"
    if args.mcp_config is None and path is not None and not path.is_file():
        path = None
    extra = plugins.mcp_servers(home, warn=warn or sys.stderr.write)
    if path is None and not extra:
        return [], []
    from karox6.mcp.client import load_mcp_tools

    tools, handles = await load_mcp_tools(path, warn=warn, extra=extra, home=home)
    return list(tools), list(handles)


async def close_mcp(handles: list[Any]) -> None:
    if handles:
        from karox6.mcp.client import close_all

        await close_all(handles)
