"""One streamed chat completion, put together from its pieces."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from karox6.core.messages import Message, ToolCall, Usage
from karox6.providers.base import Delta, DeltaCallback, ModelResponse, ProviderError
from karox6.providers.openai_errors import body_error

_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")
# Fields some servers add to a choice about how the reply ended: ReformBoss's own
# check of the reply, vLLM/SGLang's stop token, OpenRouter's upstream reason. A reply
# that ends early with finish_reason "stop" is told apart only by these.
_NOTE_KEYS = ("response_error", "stop_reason", "matched_stop", "native_finish_reason")
NOTE_MAX_CHARS = 600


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


class Accumulator:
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
        self.feed_chunk(json.loads(data), on_delta)

    def feed_chunk(self, chunk: dict[str, Any], on_delta: DeltaCallback | None) -> None:
        if isinstance(chunk, dict) and chunk.get("error"):
            raise body_error(chunk["error"])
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
            raise body_error(payload["error"])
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


def _normalize_finish(raw: str | None, has_calls: bool) -> str:
    if raw in ("length", "max_tokens"):
        return "length"
    if raw == "content_filter":
        return "content_filter"
    if has_calls:
        return "tool_calls"
    return "stop" if raw in (None, "stop", "end_turn", "tool_calls", "function_call") else "other"
