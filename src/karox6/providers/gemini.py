"""Native Gemini streaming adapter."""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from typing import Any

from karox6.core.messages import Message, ToolCall, Usage, image_note, image_payload
from karox6.effort import builtin_wire_effort
from karox6.mcp.schema import lookup
from karox6.providers._stream import StreamProvider, stream_error
from karox6.providers.base import (
    Delta,
    DeltaCallback,
    ModelRequest,
    ModelResponse,
    ProviderError,
    empty_reply,
    is_empty,
    portable_calls,
)

_THINKING_LEVEL_MODEL = re.compile(r"gemini-[34](?:\.\d+)?-")
_PRO_BUDGETS = {
    "none": 128,
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 24576,
    "max": 32768,
}
_FLASH_BUDGETS = _PRO_BUDGETS | {"none": 0, "max": 24576}
_LEGACY_BUDGETS = {"low": 1024, "medium": 8192, "high": 24576, "max": -1}


def _thinking_budget(model: str, effort: str) -> int | None:
    name = model.lower()
    if "gemini-2.5-pro" in name:
        return _PRO_BUDGETS.get(effort)
    if "gemini-2.5-flash" in name:
        return _FLASH_BUDGETS.get(effort)
    return _LEGACY_BUDGETS.get(effort)


# What `parameters` of a function knows; anything else is "Unknown name": a 400.
_SCHEMA_KEYS = {
    *("title", "description", "nullable", "default", "minimum", "maximum", "pattern"),
    *("minItems", "maxItems", "minProperties", "maxProperties", "minLength", "maxLength"),
}


def _schema(node: Any, root: Any = None, depth: int = 0) -> dict[str, Any]:
    """JSON Schema in Gemini's words. The rest is dropped: the tool checks its arguments."""
    root = node if root is None else root
    if not isinstance(node, dict) or depth > 24:
        return {}
    if "$ref" in node:
        rest = {k: v for k, v in node.items() if k != "$ref"}
        return _schema({**(lookup(root, node["$ref"]) or {}), **rest}, root, depth + 4)
    if isinstance(node.get("allOf"), list):
        rest = {k: v for k, v in node.items() if k != "allOf"}
        for part in node["allOf"]:
            if isinstance(part, dict):
                rest = {**part, **rest}
        return _schema(rest, root, depth + 1)
    out = {k: v for k, v in node.items() if k in _SCHEMA_KEYS and v is not None}
    kinds = _types_and_bounds(node, out)
    _choice(node, out)
    if node.get("format") == "date-time":
        out["format"] = "date-time"
    _children(node, out, kinds, root, depth)
    return _union(node, out, kinds, root, depth)


def _types_and_bounds(node: dict[str, Any], out: dict[str, Any]) -> list[str]:
    kinds = node.get("type")
    kinds = [k for k in (kinds if isinstance(kinds, list) else [kinds]) if isinstance(k, str)]
    if "null" in kinds and len(kinds) > 1:
        kinds.remove("null")
        out["nullable"] = True
    if len(kinds) == 1:
        out["type"] = kinds[0]
    for old, new in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        bound = node.get(old)
        if isinstance(bound, int | float) and not isinstance(bound, bool):
            step = (1 if new == "minimum" else -1) if kinds == ["integer"] else 0
            out.setdefault(new, bound + step)
    return kinds


def _children(
    node: dict[str, Any], out: dict[str, Any], kinds: list[str], root: Any, depth: int
) -> None:
    if isinstance(node.get("properties"), dict):
        out["properties"] = {k: _schema(v, root, depth + 1) for k, v in node["properties"].items()}
        asked = node.get("required")
        asked = asked if isinstance(asked, list) else []  # draft 3 had a bool here
        required = [k for k in asked if k in out["properties"]]
        if required:
            out["required"] = required
    if "array" in kinds:
        items = node.get("items") or {"anyOf": node.get("prefixItems") or []}
        out["items"] = _schema(items, root, depth + 1)


def _union(
    node: dict[str, Any], out: dict[str, Any], kinds: list[str], root: Any, depth: int
) -> dict[str, Any]:
    union = node.get("anyOf") or node.get("oneOf") or []
    if len(kinds) > 1 and not union:  # one branch per type, each with what belongs to it
        rest = {k: v for k, v in node.items() if k not in ("type", "description", "title")}
        union = [{**rest, "type": kind} for kind in kinds]
        out = {k: v for k, v in out.items() if k in ("description", "title", "nullable")}
    branches = [_schema(b, root, depth + 1) for b in union if b != {"type": "null"}]
    if len(branches) < len(union):
        out["nullable"] = True
    if len(branches) == 1:
        out = {**branches[0], **out}
    elif branches:
        out["anyOf"] = branches
    return out


def _choice(node: dict[str, Any], out: dict[str, Any]) -> None:
    """`enum` holds texts only; other fixed values are told in the description."""
    values = [node["const"]] if "const" in node else node.get("enum")
    if not isinstance(values, list) or not values:
        return
    if None in values and len(values) > 1:
        values = [v for v in values if v is not None]
        out["nullable"] = True
    if all(isinstance(v, str) and v for v in values) and out.get("type", "string") == "string":
        out.update(type="string", enum=values)
    else:
        told = "One of: " + ", ".join(json.dumps(v, ensure_ascii=False) for v in values)
        out["description"] = f"{out.get('description') or ''} {told}".strip()


def _count_tokens(usage: Usage, u: dict[str, Any]) -> None:
    usage.input_tokens = int(u.get("promptTokenCount") or 0)
    usage.cached_tokens = int(u.get("cachedContentTokenCount") or 0)
    usage.reasoning_tokens = int(u.get("thoughtsTokenCount") or 0)
    usage.output_tokens = int(u.get("candidatesTokenCount") or 0) + usage.reasoning_tokens


def _parts(m: Message, names: dict[str, str]) -> list[dict[str, Any]]:
    if m.role == "tool":
        response = {
            "name": names.get(m.tool_call_id or "", m.name or ""),
            "response": {"error" if m.is_error else "content": m.content},
        }
        return [{"functionResponse": response}]
    parts: list[dict[str, Any]] = []
    for image in m.images:
        payload = image_payload(image)
        if payload is None:
            parts.append({"text": image_note(image)})
        else:
            parts.append({"inlineData": {"mimeType": payload[0], "data": payload[1]}})
    if m.content:
        part: dict[str, Any] = {"text": m.content}
        if m.extra.get("gemini_text_signature"):
            part["thoughtSignature"] = m.extra["gemini_text_signature"]
        parts.append(part)
    for call in m.tool_calls:
        names[call.id] = call.name
        part = {"functionCall": {"name": call.name, "args": call.input()}}
        if call.extra.get("thought_signature"):
            part["thoughtSignature"] = call.extra["thought_signature"]
        parts.append(part)
    return parts


@dataclass(slots=True)
class GeminiProvider(StreamProvider):
    name: str = "gemini"

    def build_body(self, request: ModelRequest) -> dict[str, Any]:
        contents: list[dict[str, Any]] = []
        names: dict[str, str] = {}
        for m in portable_calls(request.messages):
            role = "model" if m.role == "assistant" else "user"
            parts = _parts(m, names)
            if not parts:
                continue  # the API rejects a message without parts
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": role, "parts": parts})
        body: dict[str, Any] = {"contents": contents}
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        if request.tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": _schema(t.parameters),
                        }
                        for t in request.tools
                    ]
                }
            ]
        config = self._generation_config(request)
        if config:
            body["generationConfig"] = config
        body.update(request.extra_body)
        return body

    def _generation_config(self, request: ModelRequest) -> dict[str, Any]:
        config: dict[str, Any] = {}
        if request.max_output_tokens is not None:
            config["maxOutputTokens"] = request.max_output_tokens
        if request.temperature is not None:
            config["temperature"] = request.temperature
        effort = request.reasoning_effort
        if effort and not request.effort_is_canonical:
            effort = builtin_wire_effort(effort, request.model, self.base_url)
        effort = (effort or "").lower()
        if not effort:
            return config
        if _THINKING_LEVEL_MODEL.search(request.model.lower()):
            level = "low" if effort == "none" else effort
            config["thinkingConfig"] = {"thinkingLevel": level, "includeThoughts": True}
        else:
            budget = _thinking_budget(request.model, effort)
            if budget is not None:
                thinking = {"thinkingBudget": budget}
                if budget != 0:
                    thinking["includeThoughts"] = True
                config["thinkingConfig"] = thinking
        return config

    async def complete(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse:
        text: list[str] = []
        thoughts: list[str] = []
        calls: list[ToolCall] = []
        usage = Usage(requests=1)
        finish: str | None = None
        model: str | None = None
        signature: str | None = None
        batch = secrets.token_hex(4)

        def add_part(part: dict[str, Any]) -> None:
            nonlocal signature
            if "text" in part:
                value = part["text"]
                thought = bool(part.get("thought"))
                (thoughts if thought else text).append(value)
                if not thought and part.get("thoughtSignature"):
                    signature = part["thoughtSignature"]
                if on_delta:
                    on_delta(Delta("reasoning" if thought else "text", value))
            if "functionCall" in part:
                fn = part["functionCall"]
                extra = (
                    {"thought_signature": part["thoughtSignature"]}
                    if part.get("thoughtSignature")
                    else {}
                )
                calls.append(
                    ToolCall(
                        # Gemini ids are optional; ours must stay unique across turns.
                        str(fn.get("id") or f"gemini_call_{batch}_{len(calls)}"),
                        fn.get("name", ""),
                        json.dumps(fn.get("args") or {}),
                        extra,
                    )
                )

        def feed(event: dict[str, Any]) -> None:
            nonlocal finish, model
            if event.get("error"):
                raise stream_error(event["error"])
            model = event.get("modelVersion") or model
            u = event.get("usageMetadata")
            if u:
                _count_tokens(usage, u)
            if (event.get("promptFeedback") or {}).get("blockReason"):
                finish = "PROHIBITED_CONTENT"  # the prompt was refused: no candidate comes
            for candidate in event.get("candidates") or []:
                finish = candidate.get("finishReason") or finish
                for part in (candidate.get("content") or {}).get("parts") or []:
                    add_part(part)

        headers = {"content-type": "application/json", **self.headers}
        if self.api_key:
            headers["x-goog-api-key"] = self.api_key
        await self._stream(
            self.base_url.rstrip("/")
            + f"/v1beta/models/{request.model}:streamGenerateContent?alt=sse",
            self.build_body(request),
            headers,
            feed,
            flowing=lambda: bool(text) or bool(calls),
        )
        if finish is None:
            raise ProviderError("transport", "stream ended before the response finished")
        normalized = (
            "length"
            if finish == "MAX_TOKENS"
            else ("tool_calls" if calls else "stop")
            if finish == "STOP"
            else "content_filter"
            if finish
            in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY")
            else "other"
        )
        msg = Message(
            "assistant",
            "".join(text),
            tool_calls=calls,
            reasoning="".join(thoughts) or None,
            extra={"gemini_text_signature": signature} if signature else {},
        )
        if is_empty(msg) and normalized not in ("length", "content_filter"):
            raise empty_reply(usage)
        return ModelResponse(msg, usage, normalized, model)
