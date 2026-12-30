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

from karox6.core.messages import Message, ToolCall, Usage, image_note, image_payload
from karox6.effort import builtin_wire_effort, family_for_model
from karox6.providers.base import (
    STREAM_IDLE_S,
    Delta,
    DeltaCallback,
    ErrorCode,
    ModelRequest,
    ModelResponse,
    ProviderError,
    StreamStalled,
    empty_reply,
    is_empty,
    json_post,
    network_error,
    portable_calls,
    retry_after_seconds,
    stream_lines,
)
from karox6.providers.leaked_calls import recover_leaked_calls

if TYPE_CHECKING:
    from collections.abc import Collection

    import httpx

_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")
_TOO_LONG = (  # overflow in the words of one provider each; clear in any answer
    "prompt is too long",  # Anthropic: prompt is too long: N tokens > M maximum
    "exceed context limit",  # Anthropic: input length and `max_tokens` exceed context limit
    "exceeds the maximum number of tokens",  # Gemini: The input token count (N) exceeds ...
    "maximum prompt length",  # xAI: This model's maximum prompt length is N but ...
    "exceeds the available context size",  # llama.cpp server
    "prompt exceeds max length",  # Z.ai (code 1261)
    "exceeded model token limit",  # Moonshot
    "range of input length should be",  # Alibaba: ... should be [1, N]
    "reduce the length of the messages",  # Groq
    "tokens exceed the configured limit",  # OpenAI: Input tokens exceed the configured ...
)
_TOO_LONG_RX = re.compile(r"prompt token count of \d+ exceeds the limit")  # GitHub Copilot
_CONTEXT_HINTS = (
    *_TOO_LONG,
    "context length",
    "context_length",
    "maximum context",
    "too many tokens",
    "context window",
    "input is too long",  # Bedrock: Input is too long for requested model.
)
# In a 5xx body only explicit overflow wording counts ("failed to load context window
# configuration" is a gateway fault to retry, not an overflow).
_OVERFLOW_HINTS = (
    *_TOO_LONG,
    "context_length_exceeded",
    "maximum context",
    "too many tokens",
    "exceeds the context",
    "exceed the context",
    "context length exceeded",
)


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
class OpenAIChatProvider:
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

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            import httpx

            timeout = httpx.Timeout(self.timeout_s, connect=30.0)
            self._client = httpx.AsyncClient(timeout=timeout)
        return self._client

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

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def build_body(self, request: ModelRequest) -> dict[str, Any]:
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
        effort = request.reasoning_effort
        if effort and not request.effort_is_canonical:
            effort = builtin_wire_effort(effort, request.model, self.base_url)
        if effort:
            if _openrouter_api(self.base_url):
                if "no_reasoning" not in quirks:
                    body["reasoning"] = {"effort": effort}
                elif "no_reasoning_effort" not in quirks:
                    body["reasoning_effort"] = effort
            else:
                family = family_for_model(request.model, self.base_url)
                toggle = (
                    family is not None
                    and _thinking_toggle_api(family.key, self.base_url)
                    and "no_thinking" not in quirks
                )
                if toggle:
                    body["thinking"] = {"type": "disabled" if effort == "none" else "enabled"}
                if (effort != "none" or not toggle) and "no_reasoning_effort" not in quirks:
                    body["reasoning_effort"] = effort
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
            and "no_thinking" not in quirks
            and "glm-" in body["model"].lower()
        ):
            # Before GLM-5.4 the server forgets the thinking of earlier turns unless asked not to.
            thinking = body.setdefault("thinking", {"type": "enabled"})
            if thinking["type"] == "enabled":
                thinking["clear_thinking"] = False
        if self.stream:
            body["stream"] = True
            if "no_stream_options" not in quirks:
                body["stream_options"] = {"include_usage": True}
        body.update(request.extra_body)
        return body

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
        acc = _Accumulator()
        try:
            if body.get("stream"):
                async with self._http().stream("POST", url, **json_post(body, headers)) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        raise _http_error(resp.status_code, resp.text, resp.headers)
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
                    raise _http_error(resp.status_code, resp.text, resp.headers)
                acc.feed_complete(resp.json())
        except httpx.TransportError as exc:
            raise network_error(exc) from exc
        except json.JSONDecodeError as exc:
            raise ProviderError("server", f"invalid JSON from server: {exc}") from exc
        return self._finished(acc, body, request)

    @staticmethod
    def _finished(acc: _Accumulator, body: dict[str, Any], request: ModelRequest) -> ModelResponse:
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


@dataclass(slots=True)
class _PartialCall:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def whole(self) -> bool:
        try:
            return isinstance(json.loads("".join(self.arguments)), dict)
        except ValueError:
            return False


# Fields some servers add to a choice about how the reply ended: ReformBoss's own
# check of the reply, vLLM/SGLang's stop token, OpenRouter's upstream reason. A reply
# that ends early with finish_reason "stop" is told apart only by these.
_NOTE_KEYS = ("response_error", "stop_reason", "matched_stop", "native_finish_reason")
NOTE_MAX_CHARS = 600


def _clip(value: Any) -> Any:
    """A value small enough for the session file; a long one is kept as marked text, so
    its type never misleads."""
    text = json.dumps(value, ensure_ascii=False)
    if len(text) <= NOTE_MAX_CHARS:
        return value
    return {"clipped": text[:NOTE_MAX_CHARS], "chars": len(text)}


def _notes(choice: dict[str, Any], into: dict[str, Any]) -> None:
    for key in _NOTE_KEYS:
        value = choice.get(key)
        if value in (None, "", {}, []):
            continue
        if isinstance(value, dict):
            # clipped field by field: a long detail must not hide format_error
            into[key] = {str(name): _clip(item) for name, item in list(value.items())[:20]}
        else:
            into[key] = _clip(value)


def _plain_stop(notes: dict[str, Any]) -> dict[str, Any]:
    """Notes without the stop token id a vLLM/SGLang server reports on every normal end
    (matched_stop / stop_reason as a number): it says nothing about a cut reply."""
    return {
        key: value
        for key, value in notes.items()
        if not (key in ("matched_stop", "stop_reason") and type(value) is int)
    }


class _Accumulator:
    def __init__(self) -> None:
        self.notes: dict[str, Any] = {}
        self.text: list[str] = []
        self.reasoning: list[str] = []
        self.reasoning_field: str | None = None
        self.calls: dict[int, _PartialCall] = {}
        self.latest: dict[int, int] = {}  # index a server used twice -> its newest call
        self.finish_reason: str | None = None
        self.usage = Usage(requests=1)
        self.usage_seen = False
        self.model: str | None = None
        self.done = False
        self.refused = False  # the text is the model's refusal
        self.flowing = False  # answer tokens (text or tool calls) have started to arrive

    def feed_sse_line(self, line: str, on_delta: DeltaCallback | None) -> None:
        line = line.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            return
        data = line[5:].strip()
        if data == "[DONE]":
            self.done = True
            return
        chunk = json.loads(data)
        if isinstance(chunk, dict) and chunk.get("error"):
            raise _body_error(chunk["error"])
        self._chunk(chunk, on_delta)

    def _chunk(self, chunk: dict[str, Any], on_delta: DeltaCallback | None) -> None:
        self.model = chunk.get("model") or self.model
        if chunk.get("usage"):
            self.usage_seen = True
            self._usage(chunk["usage"])
        for choice in chunk.get("choices") or []:
            if choice.get("index"):
                continue  # another version of the reply (n=2), not more of it
            delta = choice.get("delta") or {}
            text, thoughts = _texts(delta)
            self.refused = self.refused or bool(delta.get("refusal"))
            if thoughts:
                self.reasoning.append(thoughts)
                if on_delta:
                    on_delta(Delta("reasoning", thoughts))
            if text:
                self.flowing = True
                self.text.append(text)
                if on_delta:
                    on_delta(Delta("text", text))
            for name in _REASONING_FIELDS:
                thought = delta.get(name)
                if isinstance(thought, str) and thought:
                    self.reasoning.append(thought)
                    self.reasoning_field = self.reasoning_field or name
                    if on_delta:
                        on_delta(Delta("reasoning", thought))
                    break
            for part in delta.get("tool_calls") or []:
                self.flowing = True
                self._call_delta(part)
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]
            _notes(choice, self.notes)

    def _call_delta(self, part: dict[str, Any]) -> None:
        fn = part.get("function") or {}
        given = part.get("index")
        if not isinstance(given, int):
            given = len(self.calls)
        index = self.latest.get(given, given)
        old = self.calls.get(index)
        if old and part.get("id") and fn.get("name") and part["id"] != old.id and old.whole():
            # Some servers number every one of several calls 0.
            index = self.latest[given] = max(self.calls) + 1
        call = self.calls.setdefault(index, _PartialCall())
        if part.get("id"):
            call.id = part["id"]
        name = fn.get("name")
        if name and name != call.name:
            # Most servers send the name once; a few repeat it in every chunk.
            call.name = name if not call.name else call.name + name
        if fn.get("arguments"):
            call.arguments.append(_as_text(fn["arguments"]))
        if part.get("extra_content"):
            call.extra["extra_content"] = part["extra_content"]

    def feed_complete(self, payload: dict[str, Any]) -> None:
        if payload.get("error"):  # some gateways say 200 to it
            raise _body_error(payload["error"])
        self.model = payload.get("model")
        if payload.get("usage"):
            self._usage(payload["usage"])
        choices = payload.get("choices") or []
        if not choices:
            raise ProviderError("empty_response", "response has no choices")
        choice = choices[0]
        msg = choice.get("message") or {}
        text, thoughts = _texts(msg)
        self.refused = bool(msg.get("refusal"))
        self.text.append(text)
        if thoughts:
            self.reasoning.append(thoughts)
        for name in _REASONING_FIELDS:
            if isinstance(msg.get(name), str) and msg[name]:
                self.reasoning.append(msg[name])
                self.reasoning_field = name
                break
        for index, raw in enumerate(msg.get("tool_calls") or []):
            fn = raw.get("function") or {}
            call = _PartialCall(
                id=raw.get("id") or "",
                name=fn.get("name") or "",
                arguments=[_as_text(fn.get("arguments") or "")],
            )
            if raw.get("extra_content"):
                call.extra["extra_content"] = raw["extra_content"]
            self.calls[index] = call
        self.finish_reason = choice.get("finish_reason")
        _notes(choice, self.notes)
        self.done = True

    def _usage(self, raw: dict[str, Any]) -> None:
        prompt = int(raw.get("prompt_tokens") or raw.get("input_tokens") or 0)
        completion = int(raw.get("completion_tokens") or raw.get("output_tokens") or 0)
        details = raw.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or raw.get("prompt_cache_hit_tokens") or 0)
        reasoning = int((raw.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        self.usage = Usage(
            input_tokens=prompt,
            cached_tokens=cached,
            output_tokens=completion,
            reasoning_tokens=reasoning,
            requests=1,
        )

    def finished_cleanly(self) -> bool:
        """The reply is complete although the connection dropped before its end: with usage
        seen, or tool calls with a terminal finish reason other than a cut ("length") whose
        arguments are all complete JSON. Retrying it would pay for the same reply again."""
        if self.finish_reason is None:
            return False
        if self.usage_seen:
            return True
        if not self.calls or _normalize_finish(self.finish_reason, False) != "stop":
            return False  # a text reply may be one cut at max_tokens that says "stop"
        for call in self.calls.values():
            try:
                json.loads("".join(call.arguments) or "{}")
            except ValueError:
                return False
        return True

    def result(self) -> ModelResponse:
        calls = []
        for n, index in enumerate(sorted(self.calls)):
            part = self.calls[index]
            if not part.name:
                continue
            calls.append(
                ToolCall(
                    id=part.id or f"call_{n}",
                    name=part.name,
                    arguments="".join(part.arguments),
                    extra=part.extra,
                )
            )
        extra: dict[str, Any] = {}
        if self.reasoning_field and self.reasoning_field != "reasoning_content":
            extra["reasoning_field"] = self.reasoning_field
        message = Message(
            "assistant",
            "".join(self.text),
            tool_calls=calls,
            reasoning="".join(self.reasoning) or None,
            extra=extra,
        )
        finish = _normalize_finish(self.finish_reason, bool(calls))
        if finish == "other":
            # "abort", "error", ...: the server stopped generating; partial text is not
            # the model's final answer (it would end the run as completed).
            said = "; ".join(
                f"{key}={json.dumps(value, ensure_ascii=False)[:120]}"
                for key, value in self.notes.items()
            )
            raise ProviderError(
                "server",
                f"the reply stopped early (finish_reason={self.finish_reason})"
                + (f"; the server added {said}" if said else ""),
            )
        notes = _plain_stop(self.notes) if finish == "stop" else dict(self.notes)
        if self.finish_reason and self.finish_reason != finish:
            notes["finish_reason"] = self.finish_reason  # as the server said it
        return ModelResponse(
            message=message,
            usage=self.usage,
            finish_reason=finish,
            model=self.model,
            provider_notes=notes,
        )


def _body_error(err: Any) -> ProviderError:
    """An error sent where the reply should be."""
    message = err.get("message") if isinstance(err, dict) else str(err)
    code = err.get("code") if isinstance(err, dict) else None
    kind = err.get("type") if isinstance(err, dict) else None
    labels = [str(x) for x in (code, kind) if x is not None and not str(x).isdigit()]
    return _http_error(_sse_error_status(code, kind), ": ".join([*labels, str(message)]), {})


def _texts(message: dict[str, Any]) -> tuple[str, str]:
    """Text and thinking in ``content``. Mistral sends a list of parts when its model
    thinks; a model that declines says so in ``refusal`` and leaves ``content`` empty."""
    content = message.get("content") or message.get("refusal")
    if isinstance(content, str):
        return content, ""
    text, thoughts = "", ""
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            text += part["text"]
        elif isinstance(part.get("thinking"), list):
            thoughts += "".join(
                str(p.get("text") or "") for p in part["thinking"] if isinstance(p, dict)
            )
        elif isinstance(part.get("thinking"), str):
            thoughts += part["thinking"]
    return text, thoughts


def _as_text(arguments: Any) -> str:
    """Arguments are JSON in a string; a few servers send the object itself."""
    return arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)


def _sse_error_status(code: Any, kind: Any) -> int:
    """HTTP-like status for an error sent inside the stream; its code is often a string
    ("rate_limit_exceeded", "context_length_exceeded") rather than a number."""
    if str(code).isdigit() and 400 <= int(str(code)) < 600:
        return int(str(code))  # (Z.ai's own numbers, 1261 or 1302, are no HTTP status)
    label = f"{code} {kind}".lower()
    if "rate" in label or "quota" in label:
        return 429
    if any(hint in label for hint in _CONTEXT_HINTS) or "context" in label:
        return 400
    if "overload" in label:
        return 529
    return 500


def _normalize_finish(raw: str | None, has_calls: bool) -> str:
    if raw in ("length", "max_tokens"):
        return "length"
    if raw == "content_filter":
        return "content_filter"
    if has_calls:
        return "tool_calls"
    return "stop" if raw in (None, "stop", "end_turn", "tool_calls", "function_call") else "other"


# A 429/402 that means "out of money or allowance", not "too fast": retrying for minutes
# only hides the reason from the user.
_QUOTA_HINTS = (
    "insufficient_quota",
    "insufficient balance",
    "insufficient_balance",
    "exceeded your current quota",
    "quota exceeded",
    "daily_usage_exceeded",
    "billing",
    "top up your balance",
    "credit balance is too low",
    # an allowance per day: minutes of waiting do not bring it back
    "daily limit",
    "daily quota",
    "per day",
    "per-day",
    "дневной лимит",
    "суточный лимит",
)
# A "quota" refusal that names a short wait is a per-minute window in quota wording
# (Gemini's free tier: "You exceeded your current quota ... Please retry in 23s").
QUOTA_SHORT_WAIT_S = 120.0


def _http_error(status: int, text: str, headers: Any) -> ProviderError:
    snippet = " ".join(text.split())[:500]
    retry_after = retry_after_seconds(headers, text)
    code: ErrorCode
    lowered = snippet.lower()
    # A gateway may wrap the reason deep in its own text. (Only the clear words are looked
    # for there: a server may also echo the request, which can speak of anything.)
    deep = " ".join(text[:5_000].lower().split())
    too_long = _TOO_LONG_RX.search(deep) is not None or any(hint in deep for hint in _TOO_LONG)
    if status in (402, 429) and any(hint in lowered for hint in _QUOTA_HINTS):
        short = retry_after is not None and retry_after <= QUOTA_SHORT_WAIT_S
        code = "rate_limit" if status == 429 and short else "quota"
    elif status == 429:
        code = "rate_limit"
    elif status in (401, 403):
        code = "auth"
    elif status in (408, 504):
        code = "timeout"
    elif status >= 500 and (too_long or any(hint in lowered for hint in _OVERFLOW_HINTS)):
        # Gateways wrap an upstream context overflow in a 500/502; retrying the same
        # oversized request cannot succeed.
        code = "context_window"
    elif status >= 500 or status == 409:
        code = "server"
    elif too_long or any(hint in lowered for hint in _CONTEXT_HINTS):
        code = "context_window"
    else:
        code = "bad_request"
    return ProviderError(code, snippet or f"HTTP {status}", status=status, retry_after=retry_after)
