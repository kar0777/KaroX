"""Size gate: no file over 400 lines, no function with more than 15 branches.

    python scripts/code_size.py [--write]

What was over the limit when the gate came is listed in code_size.json with its size and may
only shrink: growing it, or adding a new one, fails CI. After making something smaller,
``--write`` lowers its number (it never raises one).
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

MAX_LINES = 400
MAX_BRANCHES = 15
ROOT = Path(__file__).resolve().parent.parent
KNOWN = Path(__file__).with_suffix(".json")
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
BRANCHES = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)


def branches(node: ast.AST) -> int:
    """Ways through a function; what is defined inside it counts for itself."""
    count = isinstance(node, (*BRANCHES, ast.comprehension, ast.match_case))
    count += len(node.values) - 1 if isinstance(node, ast.BoolOp) else 0
    inner = (n for n in ast.iter_child_nodes(node) if not isinstance(n, FUNCTIONS))
    return count + sum(map(branches, inner))


def functions(node: ast.AST, prefix: str) -> dict[str, int]:
    found: dict[str, int] = {}
    for child in ast.iter_child_nodes(node):
        named = isinstance(child, (*FUNCTIONS, ast.ClassDef))
        name = f"{prefix}.{child.name}" if named else prefix
        if isinstance(child, FUNCTIONS):
            found[name] = max(found.get(name, 0), 1 + branches(child))
        for key, value in functions(child, name).items():
            found[key] = max(found.get(key, 0), value)
    return found


def measure() -> dict[str, int]:
    """Everything over a limit: ``path`` -> lines, ``path:name`` -> branches."""
    over: dict[str, int] = {}
    for path in sorted(
        p for part in ("src", "tests", "scripts") for p in (ROOT / part).rglob("*.py")
    ):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(ROOT).as_posix()
        if (lines := len(text.splitlines())) > MAX_LINES:
            over[name] = lines
        for function, count in functions(ast.parse(text), "").items():
            if count > MAX_BRANCHES:
                over[f"{name}:{function[1:]}"] = count
    return over


def main() -> int:
    known: dict[str, int] = json.loads(KNOWN.read_text(encoding="utf-8")) if KNOWN.exists() else {}
    over = measure()
    grown = {k: v for k, v in over.items() if v > known.get(k, 0)} if known else {}
    for name, size in grown.items():
        unit, limit = ("branches", MAX_BRANCHES) if ":" in name else ("lines", MAX_LINES)
        print(f"{name}: {size} {unit}, allowed {known.get(name, limit)}. Split it.")
    if "--write" in sys.argv:
        kept = {k: min(v, known.get(k, v)) for k, v in over.items() if k not in grown}
        KNOWN.write_text(json.dumps(kept, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{sum(':' not in k for k in over)} files and {sum(':' in k for k in over)} functions")
    return 1 if grown else 0


if __name__ == "__main__":
    raise SystemExit(main())
