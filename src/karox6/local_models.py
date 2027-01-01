"""``karox local``: work with a model on this computer, without a key or an account.

Finds the model servers that run here, and with Ollama offers to download a model that fits."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from karox6.addresses import OLLAMA_PORT, ollama_address
from karox6.providers.catalog import CatalogError, StillLoading, chat_entries, list_entries

SERVERS = (("Ollama", OLLAMA_PORT), ("LM Studio", 1234), ("llama.cpp", 8080), ("vLLM", 8000))
FIND_TIMEOUT_S = 1.0  # a closed port on Windows takes two seconds to say so
LOADING_S = 600.0  # a large model from a slow disk
GB = 1_000_000_000
# (memory it needs, name, download); the first that fits is offered
SUGGESTED = ((44 * GB, "qwen4:35b-a3b", 37), (8 * GB, "qwen3.5:9b", 6.6), (0, "qwen3.5:4b", 3.3))
NO_SERVER = """No model server is running on this computer.

  1. Install Ollama: https://ollama.com/download
  2. Run again: karox local

KaroX then offers a model that fits this computer. LM Studio, llama.cpp and vLLM work too:
start their server and run karox local.
"""
NOT_STARTED = """Ollama is installed but does not run. Start it (the Ollama app, or in another
terminal: ollama serve) and run karox local again.
"""


@dataclass(frozen=True, slots=True)
class LocalServer:
    name: str
    base_url: str
    models: tuple[str, ...]
    loading: bool = False  # it cannot say yet which model it has

    @property
    def key(self) -> str:
        """The name its settings are saved under."""
        return self.name.lower().replace(" ", "-").replace(".", "")


async def find_servers(ports: tuple[tuple[str, int], ...] = SERVERS) -> list[LocalServer]:
    async def ask(name: str, port: int) -> LocalServer | None:
        place = ollama_address() if port == OLLAMA_PORT else f"http://127.0.0.1:{port}"
        url = f"{place}/v1"
        try:
            entries = await list_entries("openai-chat", url, None, timeout_s=FIND_TIMEOUT_S)
        except StillLoading:
            return LocalServer(name, url, (), loading=True)
        except CatalogError as exc:
            # Ollama without a model answers with an empty list.
            empty = port == OLLAMA_PORT and "no models" in str(exc)
            return LocalServer(name, url, ()) if empty else None
        return LocalServer(name, url, tuple(e.id for e in chat_entries(entries)))

    found = await asyncio.gather(*(ask(name, port) for name, port in ports))
    return [server for server in found if server is not None]


def _servers(write: Callable[[str], None]) -> list[LocalServer]:
    """Those that run; while none has a model and one is still loading it, once it has."""
    end = time.monotonic() + LOADING_S
    told = False
    while True:
        found = asyncio.run(find_servers())
        busy = [s for s in found if s.loading]
        if not busy or any(s.models for s in found) or time.monotonic() > end:
            return [s for s in found if not s.loading]
        if not told:
            write(f"{busy[0].name} is still loading its model, waiting (Ctrl+C stops).\n")
            told = True
        time.sleep(1)


def choose(
    wanted: str | None, ask: Callable[[str], str], write: Callable[[str], None]
) -> tuple[LocalServer, str] | None:
    """The server and the model to work with; None when there is nothing to work with."""
    servers = _servers(write)
    if not servers:
        write(NOT_STARTED if shutil.which("ollama") else NO_SERVER)
        return None
    rows = [(s, m) for s in servers for m in s.models]
    if wanted:
        exact = [r for r in rows if r[1] in (wanted, f"{wanted}:latest")]
        if exact:
            return exact[0]
    elif len(rows) == 1:
        return rows[0]
    elif rows:
        return _pick(rows, ask, write)
    ollama = next((s for s in servers if s.name == "Ollama"), None)
    if ollama is None:
        names = ", ".join(m for _, m in rows) or "none"
        write(f"{servers[0].name} has no model {wanted or ''} (it has: {names}).\n")
        return None
    return _download(ollama, wanted, ask, write)


def _pick(
    rows: list[tuple[LocalServer, str]], ask: Callable[[str], str], write: Callable[[str], None]
) -> tuple[LocalServer, str] | None:
    write("Models on this computer:\n")
    for n, (server, model) in enumerate(rows, 1):
        write(f"  {n}. {model}  ({server.name})\n")
    answer = ask("Number [1]: ").strip() or "1"
    if not answer.isdigit() or not 1 <= int(answer) <= len(rows):
        write("Say which one: karox local MODEL\n")
        return None
    return rows[int(answer) - 1]


def _download(
    server: LocalServer, wanted: str | None, ask: Callable[[str], str], write: Callable[[str], None]
) -> tuple[LocalServer, str] | None:
    model, size = wanted or "", ""
    if not wanted:
        _, model, size_gb = suggestion(memory_bytes())
        size = f" ({size_gb} GB)"
        write("Ollama is running and has no model yet.\n")
        small = SUGGESTED[-1][1]
        if model != small:
            write(f"(No graphics card? karox local {small} is smaller and twice as fast.)\n")
    if ask(f"Download {model}{size}, free, from ollama.com? [Y/n] ").strip().lower() in ("n", "no"):
        write(f"There is no model to work with. Later: ollama pull {model}\n")
        return None
    try:
        pull(server, model, write)
    except (OSError, ValueError) as exc:
        write(f"\nThe download failed: {exc}\n")
        return None
    return server, model


def pull(server: LocalServer, model: str, write: Callable[[str], None]) -> None:
    import httpx

    url = server.base_url.removesuffix("/v1") + "/api/pull"
    shown, done = -1, False
    try:
        with httpx.stream(
            "POST", url, json={"model": model}, timeout=None, trust_env=False
        ) as reply:
            if reply.status_code >= 400:
                raise OSError(f"Ollama answers HTTP {reply.status_code}: {reply.read()[:200]!r}")
            for line in filter(str.strip, reply.iter_lines()):
                step: dict[str, Any] = json.loads(line)
                if step.get("error"):
                    raise ValueError(step["error"])
                done = step.get("status") == "success"
                percent = 100 * (step.get("completed") or 0) // (step.get("total") or 1)
                if step.get("total") and percent != shown:
                    shown = percent
                    write(f"\r  {percent:3d}% of {step['total'] / GB:.1f} GB ")
    except httpx.HTTPError as exc:
        raise OSError(f"the connection to Ollama broke ({type(exc).__name__})") from exc
    if not done:
        raise OSError("Ollama stopped before the whole model was here")
    write("\r  downloaded.          \n")


def suggestion(memory: int) -> tuple[int, str, float]:
    return next(row for row in SUGGESTED if memory >= row[0])


def memory_bytes() -> int:
    """What a model may use: the graphics card's memory, or half of the computer's."""
    return max(_card_memory(), _main_memory() // 2)


def _card_memory() -> int:
    # On Windows a search would begin in the project's own folder.
    system = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
    tool = str(system) if sys.platform == "win32" else shutil.which("nvidia-smi")
    if tool is None:
        return 0
    query = [tool, "--query-gpu=memory.total", "--format=csv,noheader,nounits"]
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
        done = subprocess.run(
            query, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, check=False
        )
        return max(int(line) for line in done.stdout.split()) * 1024 * 1024
    return 0


def _main_memory() -> int:
    if sys.platform == "win32":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in ("total", "b", "c", "d", "e", "f", "g")
            ]

        status = Status(length=ctypes.sizeof(Status))
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return int(status.total)
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
