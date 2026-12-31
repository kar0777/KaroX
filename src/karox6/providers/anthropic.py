"""Anthropic Messages streaming adapter."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from karox6.core.messages import Message, ToolCall, Usage, image_note, image_payload
from karox6.effort import builtin_wire_effort, family_for_model
from karox6.providers._stream import StreamProvider, stream_error
from karox6.providers.base import (
    Delta,
    DeltaCallback,
    ModelRequest,
    ModelResponse,
    ProviderError,
    empty_reply,
    is_empty,
    json_post,
    portable_calls,
)

CACHE_MESSAGE_BREAKPOINTS = 2
_CLAUDE_VERSION = re.compile(r"claude-(?:opus|sonnet|haiku)-(\d+)(?:[-.](\d{1,2}))?(?!\d)")
_FABLE_VERSION = re.compile(r"claude-(?:fable|mythos)-(\d+)(?:[-.](\d{1,2}))?(?!\d)")
BINDING_BETA = "thinking-binding-controls-2026-08-01"
_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "refusal": "content_filter",  # stopped by a safeguard: not an answer
    "model_context_window_exceeded": "window",
}
_EFFORT_BUDGETS = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 32768,
    "max": 65536,
}


def adaptive_thinking(model: str) -> bool:
    """Models that take ``thinking: adaptive`` plus ``output_config.effort``: 4.6 and
    later, Fable and Mythos. They answer a ``budget_tokens`` request with HTTP 400 (4.7+)
    or deprecate it (4.6); older models only know the budget."""
    name = model.lower()
    if "fable" in name or "mythos" in name:
        return True
    match = _CLAUDE_VERSION.search(name)
    if match is None:
        return False
    major, minor = int(match.group(1)), int(match.group(2) or 0)
    return (major, minor) >= (4, 6)


def binds_thinking(model: str) -> bool:
    """Models that tie each thinking block to everything sent before it (Fable 5.1, the
    5.5 models and later): after a compaction, or a picture that is no longer resent, the
    blocks kept from before are refused with HTTP 400, on the 5.6 models always."""
    name = model.lower()
    if match := _FABLE_VERSION.search(name):
        return (int(match.group(1)), int(match.group(2) or 0)) >= (5, 1)
    match = _CLAUDE_VERSION.search(name)
    return match is not None and (int(match.group(1)), int(match.group(2) or 0)) >= (5, 5)


# Who answers a request that a model's safeguards declined.
STAND_INS = {
    "claude-sonnet-5-6": "claude-sonnet-5-5",
    "claude-sonnet-5-5": "claude-sonnet-5",
    "claude-opus-5-6": "claude-opus-4-8",
    "claude-opus-5-5": "claude-opus-4-8",
    "claude-opus-5": "claude-opus-4-8",
    "claude-fable-5-2": "claude-opus-4-8",
    "claude-fable-5-1": "claude-opus-4-8",
    "claude-fable-5": "claude-opus-4-8",
}


@dataclass(slots=True)
class _Reply:
    """One answer, put together from the events of its stream."""

    on_delta: DeltaCallback | None
    text: list[str] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    blocks: dict[int, dict[str, Any]] = field(default_factory=dict)
    fragments: dict[int, list[str]] = field(default_factory=dict)  # of tool arguments
    usage: Usage = field(default_factory=lambda: Usage(requests=1))
    finish: str = "other"
    model: str | None = None
    done: bool = False

    def flowing(self) -> bool:
        return bool(self.text) or any(self.fragments.values())

    def feed(self, event: dict[str, Any]) -> bool:
        """Take one event; True once the message is complete."""
        kind = event.get("type")
        if kind == "error":
            raise stream_error(event.get("error"))
        if kind == "message_start":
            message = event.get("message") or {}
            self.model = message.get("model")
            self._count_input(message.get("usage") or {})
        elif kind == "content_block_start":
            index = int(event.get("index", 0))
            block = self.blocks[index] = dict(event.get("content_block") or {})
            self.fragments[index] = []
            if block.get("type") == "text" and block.get("text"):
                self.text.append(block["text"])
            if block.get("type") == "thinking" and block.get("thinking"):
                self.reasoning.append(block["thinking"])
        elif kind == "content_block_delta":
            self._add(int(event.get("index", 0)), event.get("delta") or {})
        elif kind == "message_delta":
            reason = (event.get("delta") or {}).get("stop_reason")
            self.finish = _FINISH.get(str(reason), "other")
            self.usage.output_tokens = int((event.get("usage") or {}).get("output_tokens") or 0)
        elif kind == "message_stop":
            self.done = True
        return self.done

    def _count_input(self, said: dict[str, Any]) -> None:
        usage = self.usage
        usage.cached_tokens = int(said.get("cache_read_input_tokens") or 0)
        usage.written_tokens = int(said.get("cache_creation_input_tokens") or 0)
        hour = (said.get("cache_creation") or {}).get("ephemeral_1h_input_tokens")
        usage.kept_tokens = int(hour or 0)
        usage.input_tokens = (
            int(said.get("input_tokens") or 0) + usage.cached_tokens + usage.written_tokens
        )

    def _add(self, index: int, delta: dict[str, Any]) -> None:
        block = self.blocks.setdefault(index, {})
        kind = delta.get("type")
        if kind == "text_delta":
            value = delta.get("text", "")
            self.text.append(value)
            if self.on_delta:
                self.on_delta(Delta("text", value))
        elif kind == "thinking_delta":
            value = delta.get("thinking", "")
            block["thinking"] = block.get("thinking", "") + value
            self.reasoning.append(value)
            if self.on_delta:
                self.on_delta(Delta("reasoning", value))
        elif kind == "signature_delta":
            block["signature"] = block.get("signature", "") + delta.get("signature", "")
        elif kind == "input_json_delta":
            self.fragments.setdefault(index, []).append(delta.get("partial_json", ""))

    def response(self) -> ModelResponse:
        if not self.done:
            raise ProviderError("transport", "stream ended before the response finished")
        if self.finish == "window":
            # Input plus this reply filled the model's window: the conversation has to
            # shrink before the step is asked again; "continue" would hit the same wall.
            raise ProviderError(
                "context_window", "the reply stopped at the model's context window limit"
            )
        blocks = sorted(self.blocks.items())
        calls = [
            ToolCall(
                id=b.get("id", ""),
                name=b.get("name", ""),
                arguments="".join(self.fragments.get(i, [])) or json.dumps(b.get("input") or {}),
            )
            for i, b in blocks
            if b.get("type") == "tool_use"
        ]
        thinking = [
            b
            for _, b in blocks
            if b.get("type") in ("thinking", "redacted_thinking")
            # cut before its signature came: the API would refuse the next request over it
            and not (self.finish == "length" and b.get("signature") == "")
        ]
        message = Message(
            "assistant",
            "".join(self.text),
            tool_calls=calls,
            reasoning="".join(self.reasoning) or None,
            extra={"anthropic_thinking": thinking} if thinking else {},
        )
        if is_empty(message) and self.finish not in ("length", "content_filter"):
            raise empty_reply(self.usage)
        return ModelResponse(message, self.usage, self.finish, self.model)


def _messages(request: ModelRequest) -> list[dict[str, Any]]:
    """The conversation as the API takes it: turns of one role in a row are one message."""
    messages: list[dict[str, Any]] = []
    for m in portable_calls(request.messages):
        role = "assistant" if m.role == "assistant" else "user"
        blocks = _blocks(m)
        if not blocks:
            continue  # the API rejects a message with no content blocks
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})
    return messages


def _blocks(m: Message) -> list[dict[str, Any]]:
    """What one message holds, in the API's form."""
    if m.role == "tool":
        return [
            {
                "type": "tool_result",
                "tool_use_id": m.tool_call_id or "",
                "content": m.content,
                "is_error": m.is_error,
            }
        ]
    blocks: list[dict[str, Any]] = []
    if m.role == "assistant":
        blocks.extend(m.extra.get("anthropic_thinking") or [])
        if m.content.strip():  # the API refuses a text of spaces
            blocks.append({"type": "text", "text": m.content})
        for call in m.tool_calls:
            use = {"type": "tool_use", "id": call.id, "name": call.name}
            blocks.append({**use, "input": call.input()})
        return blocks
    for image in m.images:
        payload = image_payload(image)
        if payload is None:
            blocks.append({"type": "text", "text": image_note(image)})
        else:
            source = {"type": "base64", "media_type": payload[0], "data": payload[1]}
            blocks.append({"type": "image", "source": source})
    if m.content or not m.images:
        blocks.append({"type": "text", "text": m.content})
    return blocks


def _mark_cache(messages: list[dict[str, Any]], cache: dict[str, str]) -> None:
    """Say where the API keeps the conversation for the next request."""
    # Cache breakpoints (4 allowed; the system block below is one): the end of the
    # conversation, where this request writes its cache entry, and the end of the
    # user message before it, where the previous request wrote its own. The second
    # one makes the read exact: without it the API only looks 20 blocks back from
    # the new breakpoint, and a step with many parallel tool calls adds more blocks
    # than that, so the whole conversation was written to the cache again at 1.25x.
    marked = 0
    for msg in reversed(messages):
        if msg["role"] == "user" and msg["content"]:
            msg["content"][-1]["cache_control"] = dict(cache)
            marked += 1
            if marked == CACHE_MESSAGE_BREAKPOINTS:
                break


@dataclass(slots=True)
class AnthropicProvider(StreamProvider):
    name: str = "anthropic"
    binding: bool = True  # False once the server refused ``block_binding``

    @staticmethod
    def stand_in(model: str) -> str | None:
        return STAND_INS.get(model.lower())

    def build_body(self, request: ModelRequest) -> dict[str, Any]:
        cache = {"type": "ephemeral", "ttl": "1h"} if request.pauses else {"type": "ephemeral"}
        messages = _messages(request)
        _mark_cache(messages, cache)
        body: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            # Thinking counts too: models that decide how long they think need the room.
            "max_tokens": request.max_output_tokens
            or (64_000 if adaptive_thinking(request.model) else 32_000),
            "stream": True,
        }
        if request.system:
            body["system"] = [{"type": "text", "text": request.system, "cache_control": cache}]
        if request.tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.parameters}
                for t in request.tools
            ]
        self._set_thinking(body, request)
        body.update(request.extra_body)
        return body

    def _thinking_budget(self, request: ModelRequest) -> tuple[str, int | None]:
        effort = request.reasoning_effort
        if effort and not request.effort_is_canonical:
            effort = builtin_wire_effort(effort, request.model, self.base_url)
        effort = (effort or "").lower()
        family = family_for_model(request.model, self.base_url)
        if effort == "none" and family is not None and not family.can_disable:
            effort = family.mapping["none"]
        if family is not None and family.key == "claude-4-5":
            return effort, _EFFORT_BUDGETS.get(effort)
        return effort, {"low": 2048, "medium": 8192, "high": 16384, "max": 32000}.get(effort)

    def _set_thinking(self, body: dict[str, Any], request: ModelRequest) -> None:
        """How much the model thinks, in the form this model takes; the temperature only
        where it does not think."""
        effort, budget = self._thinking_budget(request)
        if effort == "none":
            body["thinking"] = {"type": "disabled"}
            if request.temperature is not None:
                body["temperature"] = request.temperature
        elif effort in _EFFORTS and adaptive_thinking(request.model):
            body["thinking"] = {"type": "adaptive"}
            if effort == "minimal":
                effort = "low"
            if effort == "xhigh" and re.search(r"-4[-.]6(?!\d)", request.model):
                effort = "high"  # 4.6 has no xhigh (HTTP 400); max it does have
            body["output_config"] = {"effort": effort}
        elif budget is not None:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            body["max_tokens"] = max(body["max_tokens"], budget + 8192)
        elif request.temperature is not None:
            body["temperature"] = request.temperature
        if self.binding and binds_thinking(request.model) and effort != "none":
            # Drop such blocks and go on instead of refusing the request.
            thinking = body.setdefault("thinking", {"type": "adaptive"})
            thinking["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}

    def _address(self) -> tuple[str, dict[str, str]]:
        headers = {
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            **self.headers,
        }
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return self.base_url.rstrip("/") + "/v1/messages", headers

    async def keep_warm(self, request: ModelRequest) -> Usage | None:
        """Read the cache entry of ``request`` once more so that it lives five minutes
        longer: the same request with no output, billed as a cache read. None when it
        cannot be done or the entry was not found (then there is nothing to keep)."""
        import httpx

        body = self.build_body(request)
        thinking = body.get("thinking") or {}
        if request.pauses or thinking.get("type") == "enabled":  # an hour already; refused
            return None
        body["max_tokens"] = 0
        del body["stream"]
        url, headers = self._address()
        if "block_binding" in thinking:
            betas = [headers.get("anthropic-beta"), BINDING_BETA]
            headers["anthropic-beta"] = ",".join(b for b in betas if b)
        try:
            reply = await self._http().post(url, **json_post(body, headers), timeout=60)
            said = reply.json().get("usage") if reply.status_code == 200 else None
            read = int(said["cache_read_input_tokens"]) if said else 0
            written = int(said.get("cache_creation_input_tokens") or 0) if said else 0
            fresh = int(said.get("input_tokens") or 0) if said else 0
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return None
        if not said:
            return None
        return Usage(
            input_tokens=fresh + read + written,
            cached_tokens=read,
            written_tokens=written,
            requests=1,
        )

    async def complete(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse:
        reply = _Reply(on_delta)
        url, headers = self._address()
        body = self.build_body(request)
        if "block_binding" in (body.get("thinking") or {}):
            betas = [headers.get("anthropic-beta"), BINDING_BETA]
            try:
                await self._stream(
                    url,
                    body,
                    {**headers, "anthropic-beta": ",".join(b for b in betas if b)},
                    reply.feed,
                    flowing=reply.flowing,
                )
            except ProviderError as exc:
                said = str(exc)
                if exc.status != 400 or not ("block_binding" in said or BINDING_BETA in said):
                    raise
                self.binding = False  # a proxy or gateway that does not know the rule
                await self._stream(
                    url, self.build_body(request), headers, reply.feed, flowing=reply.flowing
                )
        else:
            await self._stream(url, body, headers, reply.feed, flowing=reply.flowing)
        return reply.response()
