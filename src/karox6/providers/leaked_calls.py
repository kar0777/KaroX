"""Tool calls a server left in the reply text instead of parsing them.

Open-weight models write their calls in a chat-template markup that the serving stack is
supposed to turn into ``tool_calls``. Some hosts fail to (ReformBoss 2026-12-10 returned
DeepSeek's DSML as plain content): the agent then sees a text reply, takes it for the
final answer and stops after one step. This module recovers such calls.

It is used only when the reply has no structured calls, the request offered tools, and
every recovered call names one of them, so prose that merely shows the markup stays text.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterable
from typing import Any

from karox6.core.messages import ToolCall

_BAR = "[|｜]"  # the fullwidth bar of the DeepSeek templates, or a plain one
_DSML_TAG = re.compile(rf"<{_BAR}DSML{_BAR}")
_DSML_INVOKE = re.compile(rf'<{_BAR}DSML{_BAR}\s*invoke\s+name="([^"]+)"\s*>')
_DSML_PARAM = re.compile(
    rf'<{_BAR}DSML{_BAR}\s*parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>'
)
_DSML_END = re.compile(rf"</{_BAR}DSML{_BAR}\s*invoke\s*>")
_DSML_ANY = re.compile(rf"</?{_BAR}DSML{_BAR}")

_DS_CALL = re.compile(
    r"<[|｜]tool[▁_ ]call[▁_ ]begin[|｜]>(.*?)<[|｜]tool[▁_ ]call[▁_ ]end[|｜]>",
    re.S,
)
_DS_SEP = re.compile(r"<[|｜]tool[▁_ ]sep[|｜]>")
_DS_START = re.compile(r"<[|｜]tool[▁_ ]calls?[▁_ ]begin[|｜]>")

_XML_CALL = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S)
_ARG_PAIR = re.compile(r"<arg_key>(.*?)</arg_key>\s*<arg_value>(.*?)</arg_value>", re.S)


def recover_leaked_calls(text: str, tool_names: Iterable[str]) -> tuple[str, list[ToolCall]] | None:
    """Return (text before the markup, calls) when ``text`` holds tool-call markup naming
    known tools; None when it holds none (or none that names a known tool)."""
    names = set(tool_names)
    if not names or not text:
        return None
    for parse in (_dsml, _deepseek_tokens, _xml_tool_call):
        found = parse(text)
        if found is None:
            continue
        start, raw = found
        batch = secrets.token_hex(4)  # the ids stay unique across turns
        calls = [
            ToolCall(id=f"call_leaked_{batch}_{n}", name=name, arguments=json.dumps(args))
            for n, (name, args) in enumerate(raw)
            if name in names
        ]
        if calls:
            return text[:start].rstrip(), calls
    return None


def _in_code(before: str) -> bool:
    """Does text after ``before`` stand in a fenced block or in backticks?"""
    fences = sum(line.lstrip().startswith(("```", "~~~")) for line in before.split("\n"))
    return fences % 2 == 1 or before.rpartition("\n")[2].count("`") % 2 == 1


def _value(raw: str, is_string: bool) -> Any:
    if is_string:
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _dsml(text: str) -> tuple[int, list[tuple[str, dict[str, Any]]]] | None:
    first = _DSML_TAG.search(text)
    if first is None or _in_code(text[: first.start()]):
        return None  # none, or an example the model shows
    calls: list[tuple[str, dict[str, Any]]] = []
    invokes = list(_DSML_INVOKE.finditer(text))
    prose, read = "", 0  # the text around the calls, read up to here
    for i, inv in enumerate(invokes):
        prose += text[read : inv.start()]
        read = inv.start()
        if _in_code(prose):
            continue
        end = invokes[i + 1].start() if i + 1 < len(invokes) else len(text)
        body = text[inv.end() : end]
        done = _DSML_END.search(body)
        read = inv.end() + done.end() if done else end
        body = body[: done.end()] if done else body
        args: dict[str, Any] = {}
        for param in _DSML_PARAM.finditer(body):
            rest = body[param.end() :]
            stop = _DSML_ANY.search(rest)
            raw = rest[: stop.start()] if stop else rest
            closed = stop is not None and rest[stop.start() : stop.start() + 2] == "</"
            if not closed:
                raw = raw.rstrip("\n")  # a host dropped the closing tag: keep the line
            args[param.group(1)] = _value(raw, param.group(2) != "false")
        calls.append((inv.group(1), args))
    return (first.start(), calls) if calls else None


def _deepseek_tokens(text: str) -> tuple[int, list[tuple[str, dict[str, Any]]]] | None:
    matches = [
        m for m in _DS_CALL.finditer(text) if not _in_code(_DS_CALL.sub("", text[: m.start()]))
    ]
    if not matches:
        return None
    calls: list[tuple[str, dict[str, Any]]] = []
    for m in matches:
        parts = _DS_SEP.split(m.group(1), maxsplit=1)
        if len(parts) != 2:
            continue
        head, body = parts
        name = head.strip()
        if name == "function":  # V3 form: function<sep>name\n```json\n{...}\n```
            name, _, body = body.partition("\n")
            name = name.strip()
        body = body.strip()
        if body.startswith("```"):
            body = body.strip("`").removeprefix("json").strip()
        args = _object(body)
        if args is not None:
            calls.append((name, args))
    start = _DS_START.search(text) or matches[0]
    return (start.start(), calls) if calls else None


def _xml_tool_call(text: str) -> tuple[int, list[tuple[str, dict[str, Any]]]] | None:
    matches = [
        m for m in _XML_CALL.finditer(text) if not _in_code(_XML_CALL.sub("", text[: m.start()]))
    ]
    if not matches:
        return None
    calls: list[tuple[str, dict[str, Any]]] = []
    for m in matches:
        body = m.group(1)
        if body.startswith("{"):  # Hermes / Qwen: {"name": ..., "arguments": {...}}
            obj = _object(body)
            if obj is None or not isinstance(obj.get("name"), str):
                continue
            args = obj.get("arguments", obj.get("parameters", {}))
            if isinstance(args, str):
                args = _object(args)
            if isinstance(args, dict):
                calls.append((obj["name"], args))
            continue
        name, _, rest = body.partition("<arg_key>")  # GLM: name<arg_key>k</arg_key>...
        pairs = _ARG_PAIR.findall("<arg_key>" + rest) if rest else []
        calls.append((name.strip(), {k.strip(): _glm_value(v) for k, v in pairs}))
    return (matches[0].start(), calls) if calls else None


def _glm_value(raw: str) -> Any:
    stripped = raw.strip()
    if stripped[:1] in "[{" or stripped in ("true", "false", "null") or _is_number(stripped):
        try:
            return json.loads(stripped)
        except ValueError:
            pass
    return raw


def _is_number(s: str) -> bool:
    return bool(re.fullmatch(r"-?\d+(\.\d+)?", s))


def _object(raw: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None
