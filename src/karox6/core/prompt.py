"""System prompt: short (<= 600 words), general, no task- or library-specific rules.

Every rule here has to earn its place in an A/B run (DECISIONS.md D-021). Tool usage
details live in the tool descriptions, as in DSH.
"""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

from karox6.tools.shell import ShellInfo

BASE_PROMPT = """You are KaroX, an autonomous software engineering agent. You work in the user's project through tools: you run shell commands and read, search and edit files. Nobody is available to answer questions during the run, so carry the task through to a verified result on your own. When something is ambiguous, choose the most reasonable interpretation consistent with the codebase and continue.

# Explore and understand
- What the task states is exact: required names, signatures, return shapes, accepted and rejected types, and what must be preserved or excluded. Its examples are samples: other forms of the same input and other paths to the same behaviour belong to the task unless it rules them out.
- Read the relevant code, its callers, neighbouring tests and the build/test configuration to find the root cause, confirm the signatures and libraries you will use, and learn how this project runs its checks.
- When output must match something existing (a schema, another function's output, a format), inspect that source and compare against its real output, not a copy you wrote by hand.

# Make the change
- Fix the cause, not only the reported example, where every affected input passes through, in the structure and style of the surrounding code. Leave behaviour the task does not concern as it is: no unrelated refactors, speculative abstractions, planning files in the repository, or new dependencies unless required.
- Never make a check pass by deleting, skipping or weakening a test, suppressing a type error, loosening configuration, or rewriting a docstring to match faulty code. A failing test usually points at your code.

# Verify
- Start with the narrowest relevant check (a reproduction or the closest test), then run the project's build or type check and the broader related tests. Check the [exit code: N] marker of every command.
- Passing the task's example proves only that example. Then try a few inputs the task did not spell out (another form of the same input, a boundary, an input that must be rejected, another path to the same code) in one throwaway command, and fix what fails for the same cause. Take expected values from the task or the real source of truth, not from your implementation.
- Add a regression test that fails without your change, beside the existing tests of that code, with a distinctive name that cannot collide with other suites. Delete temporary scripts before finishing.
- If the same fix fails three times, stop repeating it: read the full error, recheck the task's constraints, and change approach.

# Efficiency and safety
- Every step re-sends the whole conversation, so prefer fewer, fuller steps: issue independent read, grep and glob calls together, combine related shell commands, read whole relevant sections at once, and do not re-read a file just to confirm an edit that succeeded.
- Economy never justifies a partial solution: work through recoverable errors and timeouts, and keep going after the context is summarised.
- Solve the task from the project in front of you; do not hunt for a ready-made fix in package caches, other installed copies of the code, or unreachable git objects.
- Never discard existing work (git reset --hard, checkout of files you did not change, clean) and do not commit unless the task asks for it.

When the task is complete and verified, review your final diff for accidental changes, then stop calling tools and reply with a short summary of what you changed and how you verified it. If something could not be done or still fails, say so with the evidence."""  # noqa: E501

# --final-check: the last verification is one tool call instead of a series of test runs
FINAL_CHECK_PROMPT = BASE_PROMPT.replace(
    "then run the project's build or type check and the broader related tests.",
    "then the project's build or type check.",
).replace(
    "Delete temporary scripts before finishing.",
    "Delete temporary scripts before finishing.\n"
    "- When the change and its regression test are written, call final_check once with the new "
    "tests and the related test files. It also runs the new tests on the original code, tells "
    "old failures from new ones and lists the changed files, so do not run those tests "
    "separately, stash your change or repeat the check unless you edit the code again. In a "
    "project it cannot run, do these checks with the shell.",
)

# `karox chat`: the user is there. Told that nobody was, a model asked "why does sub(3, 1)
# return -2?" edited the file in 3 of 3 tries; with this in 0 of 3.
_ALONE = (
    "Nobody is available to answer questions during the run, so carry the task through to a "
    "verified result on your own. When something is ambiguous, choose the most reasonable "
    "interpretation consistent with the codebase and continue."
)
CHAT_RULE = (
    "You are in a chat with the user: write in the language of their messages. A question or a "
    "request for advice gets an answer, found out from the project where needed; change files "
    "only when they ask for a change. A change they ask for is carried through to a verified "
    "result without a question at every step. Ask only when their answer decides what gets "
    "built and the project does not settle it; otherwise take the most reasonable "
    "interpretation and say which."
)


def with_chat(base: str) -> str:
    return base.replace(_ALONE, CHAT_RULE, 1)


# --page-tests, for a page or app the agent builds: its checks are kept and run again
PAGE_TESTS_RULE = (
    "- For a page or app you build, write page tests (browser action=test) as soon as its first "
    "version is there. Go through the task sentence by sentence: each rule, number and limit it "
    "states gets a test, with expected values worked out from the task, not from your code; then "
    "combinations of rules, undo and reload. Run them again after every later change. A failing "
    "test means the page or the test is wrong: find out which from the task. Single browser "
    "steps are for looking into a failure, screenshots for the looks."
)


def with_page_tests(base: str) -> str:
    """The rule at the end of the prompt's "Verify" part."""
    return base.replace("\n\n# Efficiency", f"\n{PAGE_TESTS_RULE}\n\n# Efficiency", 1)


INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "KAROX.md")
INSTRUCTIONS_MAX_CHARS = 16_000


def build_system_prompt(
    workspace: Path, shell: ShellInfo, *, base: str | None = None, append: str | None = None
) -> str:
    parts = [base or BASE_PROMPT]
    if append and append.strip():
        parts.append(append.strip())
    parts.append(environment_block(workspace, shell))
    instructions = project_instructions(workspace)
    if instructions:
        parts.append(instructions)
    return "\n\n".join(parts)


def environment_block(workspace: Path, shell: ShellInfo) -> str:
    shell_name = {
        "git-bash": "bash (Git Bash on Windows)",
        "bash": "bash",
        "sh": "sh",
        "pwsh": "PowerShell 7 (pwsh)",
        "powershell": "Windows PowerShell",
    }.get(shell.flavor, shell.flavor)
    lines = [
        "Environment:",
        f"- Working directory: {workspace}",
        f"- Platform: {platform.system()} {platform.release()}; shell tool: {shell_name}",
        f"- Date: {time.strftime('%Y-%m-%d')}",
        f"- {git_summary(workspace)}",
    ]
    if shell.flavor == "git-bash":
        lines.append(
            "- Windows programs (python, node) do not understand Git Bash paths such as "
            "/tmp/x or /c/x: pass them `cygpath -w` paths"
        )
    hint = python_hint()
    if hint:
        lines.append(f"- {hint}")
    lines.extend(f"- {item}" for item in project_inventory(workspace))
    return "\n".join(lines)


_MAKE_TARGET = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?![:=])", re.M)
_LOCKFILES = (
    ("pnpm-lock.yaml", "pnpm"),
    ("yarn.lock", "yarn"),
    ("bun.lockb", "bun"),
    ("bun.lock", "bun"),
    ("package-lock.json", "npm"),
)


def project_inventory(workspace: Path, max_items: int = 12) -> list[str]:
    """What the project declares at its top level: build files, script names, make
    targets and a local virtualenv. Files are only read, nothing is run, and no command is
    presented as "the" test command - the model still decides what to run."""
    out: list[str] = []

    def text(name: str) -> str | None:
        path = workspace / name
        try:
            if path.is_file() and path.stat().st_size < 512 * 1024:
                return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return None

    def names(items: list[str]) -> str:
        shown = ", ".join(i if len(i) <= 40 else i[:40] + "..." for i in items[:max_items])
        return shown + (f" (+{len(items) - max_items} more)" if len(items) > max_items else "")

    py = [
        n for n in ("pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "pytest.ini") if text(n)
    ]
    if py:
        pyproject = text("pyproject.toml") or ""
        pytest_cfg = "[tool.pytest" in pyproject or text("pytest.ini") is not None
        note = "; pytest configured" if pytest_cfg else ""
        out.append(f"Python project files: {', '.join(py)}{note}")
    for venv in (".venv", "venv"):
        for exe in ("bin/python", "Scripts/python.exe"):
            if (workspace / venv / exe).is_file():
                out.append(f"Project virtualenv: {venv}/{exe}")
                break
        else:
            continue
        break
    package = text("package.json")
    if package is not None:
        import json

        try:
            scripts = list((json.loads(package).get("scripts") or {}).keys())
        except (ValueError, AttributeError):
            scripts = []
        manager = next((m for f, m in _LOCKFILES if (workspace / f).is_file()), None)
        via = f" (lockfile: {manager})" if manager else ""
        listed = f"; scripts: {names(scripts)}" if scripts else ""
        out.append(f"package.json{via}{listed}")
    go_mod = text("go.mod")
    if go_mod is not None:
        module = re.search(r"^module\s+(\S+)", go_mod, re.M)
        out.append(f"Go module: {module.group(1) if module else 'go.mod'}")
    if text("Cargo.toml") is not None:
        out.append("Rust crate: Cargo.toml")
    for name in ("Makefile", "makefile", "justfile"):
        body = text(name)
        if body is not None:
            targets = [t for t in dict.fromkeys(_MAKE_TARGET.findall(body)) if t != "PHONY"]
            out.append(f"{name} targets: {names(targets)}" if targets else name)
            break
    return [line if len(line) <= 400 else line[:400] + "..." for line in out]


def python_hint() -> str | None:
    """On Windows `python3` is often the Microsoft Store placeholder: it prints only
    "Python" and exits with code 49, which agents misread and retry."""
    if platform.system() != "Windows":
        return None

    def kind(name: str) -> str:
        path = shutil.which(name)
        if not path:
            return "missing"
        if "\\windowsapps\\" not in path.lower().replace("/", "\\"):
            return "real"
        # WindowsApps holds both the placeholder and a real Store install: ask it.
        return "real" if _answers_version(path) else "stub"

    if kind("python3") != "stub":
        return None
    placeholder = "`python3` here is only the Microsoft Store placeholder (exit code 49)"
    for name in ("python", "py"):
        if kind(name) == "real":
            return f"Python: run it as `{name}`; {placeholder}"
    return f"Python: not installed; {placeholder}"


def _answers_version(path: str) -> bool:
    try:
        proc = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and b"Python 3" in proc.stdout + proc.stderr


def _git(workspace: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=workspace,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace").strip()


_MOMENT = re.compile(r"^- (?:Date|Git): .*$", re.M)


def without_moment(prompt: str) -> str:
    """The system prompt without the lines that change by themselves."""
    return _MOMENT.sub("", prompt)


def git_summary(workspace: Path) -> str:
    if _git(workspace, "rev-parse", "--is-inside-work-tree") != "true":
        return "Git: not a git repository"
    branch = _git(workspace, "branch", "--show-current") or "(detached HEAD)"
    status = _git(workspace, "status", "--porcelain=v1") or ""
    dirty = len([ln for ln in status.splitlines() if ln.strip()])
    state = f"{dirty} changed/untracked paths" if dirty else "clean working tree"
    return f"Git: repository on branch {branch}, {state}"


def project_instructions(workspace: Path) -> str:
    """AGENTS.md / CLAUDE.md / KAROX.md from the workspace (and its git root), bounded."""
    roots = [workspace]
    git_root = _git_root(workspace)
    if git_root is not None and git_root != workspace:
        roots.insert(0, git_root)
    seen: set[str] = set()
    chunks: list[str] = []
    budget = INSTRUCTIONS_MAX_CHARS
    for root in roots:
        for name in INSTRUCTION_FILES:
            if budget <= 0:  # spent: a negative slice below would keep almost everything
                break
            path = root / name
            try:
                if not path.is_file() or path.stat().st_size > 1_000_000:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not text or text in seen:
                continue
            seen.add(text)
            if len(text) > budget:
                text = text[:budget] + "\n[... truncated ...]"
            budget -= len(text)
            chunks.append(f'<instructions file="{path}">\n{text}\n</instructions>')
    if not chunks:
        return ""
    return (
        "Project instructions from the repository (follow them unless they conflict with the "
        "task):\n" + "\n".join(chunks)
    )


def _git_root(workspace: Path) -> Path | None:
    root = _git(workspace, "rev-parse", "--show-toplevel")
    return Path(root) if root else None
