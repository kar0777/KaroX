"""A command line taken apart: words, redirections, commands inside it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

_REDIR_OPS = ("&>>", "&>", "<<<", "<<-", "<<", "<&", "<>", ">>", ">&", ">|", "<", ">")
_FD_REDIR_OPS = ("<<<", "<<-", "<<", "<&", "<>", ">>", ">&", ">|", "<", ">")
_PWSH_ALL_REDIR_OPS = (">>", ">&", ">")
_OUTPUT_REDIR_OPS = {">", ">>", ">|", "<>", "&>", "&>>", ">&"}


@dataclass(frozen=True, slots=True)
class _Token:
    kind: Literal["word", "sep", "redir"]
    value: str


def _match_prefix(text: str, pos: int, prefixes: tuple[str, ...]) -> str | None:
    for op in prefixes:
        if text.startswith(op, pos):
            return op
    return None


def _tokenize(text: str, shell: str = "bash") -> list[_Token]:
    tokens: list[_Token] = []
    escape = {"bash": "\\", "pwsh": "`"}.get(shell, "")
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "\n":
            tokens.append(_Token("sep", "\n"))
            i += 1
            continue
        if text.startswith(("&&", "||"), i):
            tokens.append(_Token("sep", text[i : i + 2]))
            i += 2
            continue
        if shell == "bash" and text.startswith("|&", i):
            tokens.append(_Token("sep", "|"))
            i += 2
            continue
        if op := _match_prefix(text, i, _REDIR_OPS):
            tokens.append(_Token("redir", op))
            i += len(op)
            continue
        if ch in ";|&()":
            tokens.append(_Token("sep", ch))
            i += 1
            continue
        after_redir = bool(tokens) and tokens[-1].kind == "redir"
        if not after_redir and ch.isdigit():
            j = i
            while j < n and text[j].isdigit():
                j += 1
            if op := _match_prefix(text, j, _FD_REDIR_OPS):
                tokens.append(_Token("redir", op))
                i = j + len(op)
                continue
        if (
            not after_redir
            and shell == "pwsh"
            and ch == "*"
            and (op := _match_prefix(text, i + 1, _PWSH_ALL_REDIR_OPS))
        ):
            tokens.append(_Token("redir", op))
            i += 1 + len(op)
            continue
        buf: list[str] = []
        while i < n:
            c = text[i]
            if c in " \t\r\n;|&()<>":
                break
            if c == "'":
                end = text.find(c, i + 1)
                end = n if end < 0 else end
                buf.append(text[i + 1 : end])
                i = end + 1
            elif c == '"':
                i += 1
                while i < n and text[i] != '"':
                    if text[i] == escape and text[i + 1 : i + 2] in ('"', escape):
                        i += 1
                    buf.append(text[i : i + 1])
                    i += 1
                i += 1
            elif c == escape and text[i + 1 : i + 2] in ("'", '"', escape):
                # bash drops the backslash of an unquoted Windows path; keep it readable
                buf.append(text[i + 1] if text[i + 1] != "\\" else "\\\\")
                i += 2
            else:
                buf.append(c)
                i += 1
        tokens.append(_Token("word", "".join(buf)))
    return tokens


def _split_redirections(segment: list[_Token]) -> tuple[list[str], list[str], list[str]]:
    """Separate command arguments from redirection operators and their targets.

    Returns ``(args, output_targets, herestrings)``.
    """
    args: list[str] = []
    outputs: list[str] = []
    herestrings: list[str] = []
    i = 0
    while i < len(segment):
        tok = segment[i]
        if tok.kind == "redir":
            if i + 1 < len(segment) and segment[i + 1].kind == "word":
                target = segment[i + 1].value
                if tok.value in _OUTPUT_REDIR_OPS:
                    outputs.append(target)
                elif tok.value == "<<<":
                    herestrings.append(target)
                i += 2
            else:
                i += 1
        else:
            args.append(tok.value)
            i += 1
    return args, outputs, herestrings


def _substitutions(text: str, shell: str) -> list[str]:
    """Bodies of ``$(...)`` and backtick substitutions that the shell would execute.

    Single quotes are literal only outside double quotes, and ``$(...)`` may nest.
    """
    bash = shell == "bash"
    found: list[str] = []
    i, n, double = 0, len(text), False
    while i < n:
        char = text[i]
        if (char == "\\" and bash) or (char == "`" and not bash):
            i += 2  # an escaped character (PowerShell escapes with a backtick)
            continue
        if char == "'" and not double:
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
            continue
        if char == '"':
            double = not double
        elif char == "`":
            end = text.find("`", i + 1)
            end = n if end < 0 else end
            found.append(text[i + 1 : end])
            i = end + 1
            continue
        elif text.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                j += 1
            found.append(text[i + 2 : j - 1 if depth == 0 else n])
            i = j
            continue
        i += 1
    return found
