"""OpenAI-compatible Chat Completions provider (streaming, tool calls, usage).

Works with OpenAI, DeepSeek, OpenRouter, LiteLLM gateways, vLLM, llama.cpp and the
Gemini OpenAI-compatible endpoint. Round-trips what such servers need back: the model's
thinking (``reasoning_content`` or ``reasoning``, see ``to_wire``) and ``extra_content``
on tool calls (Gemini ``thought_signature``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from karox6.core.messages import Message, image_note, image_payload
from karox6.effort import builtin_wire_effort, family_for_model
from karox6.providers.base import (
    STREAM_IDLE_S,
    DeltaCallback,
    HttpClient,
    ModelRequest,
    ModelResponse,
    ProviderError,
    StreamStalled,
    empty_reply,
    is_empty,
    json_post,
    network_error,
    portable_calls,
    stream_lines,
)
from karox6.providers.leaked_calls import recover_leaked_calls
from karox6.providers.openai_errors import http_error
from karox6.providers.openai_stream import Accumulator

if TYPE_CHECKING:
    from collections.abc import Collection

    import httpx


# (what to change, the field the server's error names)
_QUIRKS = (
    ("max_completion_tokens", "max_completion_tokens"),
    ("no_temperature", "temperature"),
    ("no_stream_options", "stream_options"),
    ("no_reasoning_effort", "reasoning_effort"),
    ("no_reasoning_content", "reasoning_content"),  # on the messages of the history
    ("no_reasoning_text", "reasoning_text"),
    ("no_thinking", "thinking"),
    ("no_reasoning", "reasoning"),
)
# The server gave up in the middle (vLLM, SGLang, OpenRouter, DeepSeek): a call may be cut.
_BROKEN_OFF = ("abort", "error", "insufficient_system_resource")
_REFUSAL_WORDS = (
    "unsupported",
    "not supported",
    "does not support",
    "unknown",
    "unrecognized",
    "unexpected",
    "extra inputs",
    "not permitted",
    "only the default",
)


def _host_is(base_url: str, domain: str) -> bool:
    host = (urlsplit(base_url).hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def _openrouter_api(base_url: str) -> bool:
    return _host_is(base_url, "openrouter.ai")


# OpenAI's models before GPT-5.6 find their cache by this key; later ones need none.
_CACHE_BY_KEY = re.compile(r"^(?:gpt-4\.1|gpt-4o|gpt-5(?![.\d])|gpt-5\.[1-5](?!\d)|o[134](?!\d))")


def cache_key_helps(model: str, base_url: str) -> bool:
    return _host_is(base_url, "api.openai.com") and bool(_CACHE_BY_KEY.match(model.lower()))


def _zhipu_api(base_url: str) -> bool:
    return _host_is(base_url, "api.z.ai") or _host_is(base_url, "open.bigmodel.cn")


def _thinking_toggle_api(family_key: str, base_url: str) -> bool:
    if family_key == "deepseek":
        return _host_is(base_url, "api.deepseek.com")
    if family_key == "glm-5-2":
        return _zhipu_api(base_url)
    return False


@dataclass(slots=True)
class OpenAIChatProvider(HttpClient):
    base_url: str
    api_key: str | None = None
    name: str = "openai-chat"
    stream: bool = True
    timeout_s: float = 900.0
    headers: dict[str, str] = field(default_factory=dict)
    stream_idle_s: float | None = STREAM_IDLE_S  # silence allowed once the answer flows
    # What this server turned out not to accept (learned from its 400 answers, see
    # ``_learn``): the request is then built without it for the rest of the session.
    quirks: set[str] = field(default_factory=set)
    _client: httpx.AsyncClient | None = None

    def _learn(self, exc: ProviderError) -> bool:
        """A request field this server refuses, read from its error: True when the next
        request will differ (so it is worth sending again). OpenAI's reasoning models
        want ``max_completion_tokens`` instead of ``max_tokens`` and no ``temperature``;
        some compatible servers reject ``stream_options`` or ``reasoning_effort``."""
        if exc.code != "bad_request" or exc.status not in (400, 422):
            return False
        text = str(exc).lower()
        if not any(word in text for word in _REFUSAL_WORDS):
            return False
        for quirk, field_name in _QUIRKS:
            if quirk not in self.quirks and field_name in text:
                self.quirks.add(quirk)
                return True
        return False

    def build_body(self, request: ModelRequest) -> dict[str, Any]:
        messages = self._messages(request)
        body: dict[str, Any] = {"model": request.model, "messages": messages}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in request.tools
            ]
        quirks = self.quirks
        if request.max_output_tokens:
            name = "max_completion_tokens" if "max_completion_tokens" in quirks else "max_tokens"
            body[name] = request.max_output_tokens
        if request.temperature is not None and "no_temperature" not in quirks:
            body["temperature"] = request.temperature
        self._set_reasoning(body, request)
        self._set_cache(body, request)
        if self.stream:
            body["stream"] = True
            if "no_stream_options" not in quirks:
                body["stream_options"] = {"include_usage": True}
        body.update(request.extra_body)
        return body

    def _messages(self, request: ModelRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        refused = {"reasoning_content"} if "no_reasoning_content" in self.quirks else set()
        if "no_reasoning_text" in self.quirks:
            refused.add("reasoning_text")
        if "no_reasoning" in self.quirks and not _openrouter_api(self.base_url):
            refused.add("reasoning")  # (on OpenRouter that is the effort parameter)
        limit = 40 if _host_is(self.base_url, "openai.com") else 1000
        history = portable_calls(request.messages, own_ids=True, longest_id=limit)
        messages.extend(to_wire(m, refused) for m in history)
        return messages

    def _set_reasoning(self, body: dict[str, Any], request: ModelRequest) -> None:
        effort = request.reasoning_effort
        if effort and not request.effort_is_canonical:
            effort = builtin_wire_effort(effort, request.model, self.base_url)
        if not effort:
            return
        quirks = self.quirks
        if _openrouter_api(self.base_url):
            if "no_reasoning" not in quirks:
                body["reasoning"] = {"effort": effort}
                return
        else:
            family = family_for_model(request.model, self.base_url)
            toggle = (
                family is not None
                and _thinking_toggle_api(family.key, self.base_url)
                and "no_thinking" not in quirks
            )
            if toggle:
                if effort == "none":
                    body["thinking"] = {"type": "disabled"}
                    return
                body["thinking"] = {"type": "enabled"}
        if "no_reasoning_effort" not in quirks:
            body["reasoning_effort"] = effort

    def _set_cache(self, body: dict[str, Any], request: ModelRequest) -> None:
        if _openrouter_api(self.base_url) and "claude" in request.model.lower():
            # Claude is cached only on request; without this every step paid for the whole
            # conversation. OpenRouter moves the mark along as the conversation grows.
            body["cache_control"] = {
                "type": "ephemeral",
                **({"ttl": "1h"} if request.pauses else {}),
            }
        if request.cache_key and cache_key_helps(request.model, self.base_url):
            body["prompt_cache_key"] = request.cache_key
        if (
            _zhipu_api(self.base_url)
            and "no_thinking" not in self.quirks
            and "glm-" in body["model"].lower()
        ):
            # Before GLM-5.4 the server forgets the thinking of earlier turns unless asked not to.
            thinking = body.setdefault("thinking", {"type": "enabled"})
            if thinking["type"] == "enabled":
                thinking["clear_thinking"] = False

    async def complete(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse:
        while True:
            try:
                return await self._attempt(request, on_delta)
            except ProviderError as exc:
                # A field the server refuses is dropped (or renamed) and the request
                # sent again at once: nothing was generated or billed for a 400.
                if not self._learn(exc):
                    raise

    async def _attempt(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse:
        import httpx

        url = self.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json", **self.headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = self.build_body(request)
        acc = Accumulator()
        try:
            if body.get("stream"):
                async with self._http().stream("POST", url, **json_post(body, headers)) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        raise http_error(resp.status_code, resp.text, resp.headers)
                    if "application/json" in resp.headers.get("content-type", ""):
                        # a server that does not stream sends the whole reply at once
                        acc.feed_complete(json.loads(await resp.aread()))
                        return self._finished(acc, body, request)
                    try:
                        async for line in stream_lines(
                            resp, self.stream_idle_s, lambda: acc.flowing
                        ):
                            acc.feed_sse_line(line, on_delta)
                            if acc.done:
                                break  # a reset after [DONE] must not discard the reply
                    except (httpx.TimeoutException, httpx.TransportError, StreamStalled):
                        # The connection dropped after the reply finished (finish reason
                        # and usage arrived, only [DONE] is missing): keep it rather than
                        # pay for the whole request again. Without usage the max_tokens
                        # check below could not run, so that case is retried.
                        if not acc.finished_cleanly():
                            raise
                    if acc.finish_reason is None and not (acc.done and acc.usage_seen):
                        # A proxy may close the stream with [DONE] after its upstream
                        # dropped mid-reply; partial text is not an answer. A gateway that
                        # never sends finish_reason still sends the final usage chunk.
                        raise ProviderError(
                            "transport", "stream ended before the response finished"
                        )
            else:
                resp = await self._http().post(url, **json_post(body, headers))
                if resp.status_code >= 400:
                    raise http_error(resp.status_code, resp.text, resp.headers)
                acc.feed_complete(resp.json())
        except httpx.TransportError as exc:
            raise network_error(exc) from exc
        except json.JSONDecodeError as exc:
            raise ProviderError("server", f"invalid JSON from server: {exc}") from exc
        return self._finished(acc, body, request)

    @staticmethod
    def _finished(acc: Accumulator, body: dict[str, Any], request: ModelRequest) -> ModelResponse:
        response = acc.result()
        if acc.finish_reason in _BROKEN_OFF:
            raise ProviderError("server", f"the server broke the reply off ({acc.finish_reason})")
        stopped = response.finish_reason == "stop" and not response.message.tool_calls
        if request.tools and stopped and not acc.refused:
            # A host that did not parse the model's call markup sends it as text; taken as
            # the final answer it would end the run after one step.
            leaked = recover_leaked_calls(
                response.message.content, (tool.name for tool in request.tools)
            )
            if leaked is not None:
                response.message.content, response.message.tool_calls = leaked
                response.finish_reason = "tool_calls"
        cap = body.get("max_tokens") or body.get("max_completion_tokens")  # as sent
        cut = response.finish_reason in ("length", "content_filter")
        if cap and not cut and response.usage.output_tokens == cap:
            # Some routers report tool_calls (or stop) for a reply cut at max_tokens; its
            # last call's arguments are then incomplete, so treat it as the cut it is.
            response.finish_reason = "length"
        if is_empty(response.message) and response.finish_reason not in (
            "length",
            "content_filter",
        ):
            raise empty_reply(response.usage)
        return response


def to_wire(m: Message, refused: Collection[str] = ()) -> dict[str, Any]:
    """One message as the API takes it. The thinking goes back under both common names: a
    server drops the one it does not read without a word (vLLM read only ``reasoning`` for
    a while, SGLang reads only ``reasoning_content``, and a gateway may send one name and
    read the other), and the model would then plan anew at every step. ``refused`` are the
    names this server answered with an error."""
    if m.role == "tool":
        return {"role": "tool", "tool_call_id": m.tool_call_id or "", "content": m.content}
    if m.role == "assistant":
        # content null is valid only beside tool calls (a reasoning-only reply cut at the
        # token limit has neither).
        out: dict[str, Any] = {
            "role": "assistant",
            "content": (m.content or None) if m.tool_calls else m.content,
        }
        if m.tool_calls:
            out["tool_calls"] = []
            for call in m.tool_calls:
                wire: dict[str, Any] = {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments or "{}"},
                }
                if "extra_content" in call.extra:
                    wire["extra_content"] = call.extra["extra_content"]
                out["tool_calls"].append(wire)
        if m.reasoning:
            used = str(m.extra.get("reasoning_field") or "reasoning_content")
            for name in (used, "reasoning_content", "reasoning"):
                if name not in refused:
                    out[name] = m.reasoning
        return out
    if m.images:
        parts: list[dict[str, Any]] = [{"type": "text", "text": m.content}] if m.content else []
        for image in m.images:
            payload = image_payload(image)
            if payload is None:
                parts.append({"type": "text", "text": image_note(image)})
            else:
                url = f"data:{payload[0]};base64,{payload[1]}"
                parts.append({"type": "image_url", "image_url": {"url": url}})
        return {"role": m.role, "content": parts}
    return {"role": m.role, "content": m.content}
