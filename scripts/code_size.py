"""Size gate: no file over 400 lines, no function with more than 20 branches."""

from __future__ import annotations

import ast
from pathlib import Path

MAX_LINES = 400
MAX_BRANCHES = 20
ROOT = Path(__file__).resolve().parent.parent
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


def main() -> int:
    over: list[str] = []
    for path in sorted(
        p for part in ("src", "tests", "scripts") for p in (ROOT / part).rglob("*.py")
    ):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(ROOT).as_posix()
        if (lines := len(text.splitlines())) > MAX_LINES:
            over.append(f"{name}: {lines} lines, allowed {MAX_LINES}. Split it.")
        for function, count in functions(ast.parse(text), "").items():
            if count > MAX_BRANCHES:
                where = f"{name}:{function[1:]}"
                over.append(f"{where}: {count} branches, allowed {MAX_BRANCHES}. Split it.")
    print("\n".join(over) or "Sizes are fine")
    return 1 if over else 0


if __name__ == "__main__":
    raise SystemExit(main())
